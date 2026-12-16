"""
Real-Time Deep Learning Face Anti-Spoofing (Presentation Attack Detection).
Uses the pre-trained Silent-Face-Anti-Spoofing MiniFASNetV2 ONNX neural network
(2.7x context crop -> 80x80 BGR -> 3-class softmax: 0=Print/Paper, 1=Real Live, 2=Screen/Replay)
running natively in OpenCV DNN on CPU (~5-8 ms per face), combined with static-photo motion checks.
"""

from collections import deque
from dataclasses import dataclass
import logging
import os
from typing import Dict, List, Optional
import cv2
import numpy as np

from backend.app.cv.types import DetectedFace, TrackedFace

logger = logging.getLogger(__name__)


@dataclass
class LivenessResult:
    """Result of anti-spoofing / presentation attack evaluation."""
    is_live: bool
    score: float  # Probability of being a REAL live human face (0.0 -> 1.0)
    reason: str
    signals: Dict[str, float]


class FaceAntiSpoofDetector:
    """
    Deep Learning MiniFASNetV2 ONNX Anti-Spoofing Detector.
    Specifically trained to block:
    - Smartphone & laptop screen replay attacks (class 2)
    - Printed photos, posters, and paper cut-outs (class 0)
    while passing real live human faces (class 1).
    """

    def __init__(
        self,
        model_path: str = "./models/minifasnet_v2.onnx",
        liveness_threshold: float = 0.45,
        screen_block_threshold: float = 0.35,
        print_block_threshold: float = 0.58,
        crop_scale: float = 2.7,
        input_size: int = 80,
        min_face_size_for_check: int = 28,
    ):
        self.model_path = model_path
        self.liveness_threshold = liveness_threshold
        self.screen_block_threshold = screen_block_threshold
        self.print_block_threshold = print_block_threshold
        self.crop_scale = crop_scale
        self.input_size = input_size
        self.min_face_size_for_check = min_face_size_for_check

        self._net: Optional[cv2.dnn.Net] = None
        if os.path.exists(self.model_path):
            try:
                self._net = cv2.dnn.readNetFromONNX(self.model_path)
                self._net.setPreferableBackend(cv2.dnn.DNN_BACKEND_OPENCV)
                self._net.setPreferableTarget(cv2.dnn.DNN_TARGET_CPU)
                logger.info(f"MiniFASNetV2 Anti-Spoofing ONNX model loaded from {self.model_path}")
            except Exception as e:
                logger.error(f"Failed loading MiniFASNetV2 ONNX model: {e}")
                self._net = None
        else:
            logger.warning(f"MiniFASNetV2 ONNX model not found at {self.model_path}; anti-spoofing degraded.")

        # Temporal smoothing buffers per track_id
        self._track_prob_history: Dict[int, deque] = {}
        self._track_motion_history: Dict[int, deque] = {}
        self._track_spoof_streak: Dict[int, int] = {}

    def _crop_context_box(self, frame_bgr: np.ndarray, bbox: tuple) -> np.ndarray:
        """
        Official Silent-Face-Anti-Spoofing 2.7x context crop centered on the face bbox.
        Capturing 2.7x context around the face allows MiniFASNetV2 to inspect phone/laptop
        bezels, screen backlight transitions, paper edges, and 3D head-to-background depth.
        """
        src_h, src_w = frame_bgr.shape[:2]
        x, y, box_w, box_h = bbox

        scale = min((src_h - 1) / max(1, box_h), min((src_w - 1) / max(1, box_w), self.crop_scale))
        new_w = box_w * scale
        new_h = box_h * scale
        center_x = x + box_w / 2.0
        center_y = y + box_h / 2.0

        left_x = max(0, int(center_x - new_w / 2.0))
        top_y = max(0, int(center_y - new_h / 2.0))
        right_x = min(src_w - 1, int(center_x + new_w / 2.0))
        bottom_y = min(src_h - 1, int(center_y + new_h / 2.0))

        crop = frame_bgr[top_y : bottom_y + 1, left_x : right_x + 1]
        if crop.size == 0:
            return cv2.resize(frame_bgr, (self.input_size, self.input_size))
        return cv2.resize(crop, (self.input_size, self.input_size), interpolation=cv2.INTER_LINEAR)

    def evaluate(
        self,
        frame_bgr: np.ndarray,
        det: DetectedFace,
        track: Optional[TrackedFace] = None,
    ) -> LivenessResult:
        """Evaluates whether the detected face is a real live person or a spoof (phone/laptop/photo)."""
        x, y, w, h = det.bbox
        if w < self.min_face_size_for_check or h < self.min_face_size_for_check:
            return LivenessResult(
                is_live=False,
                score=0.0,
                reason="Face too small/far to verify liveness",
                signals={},
            )

        if self._net is None:
            return LivenessResult(is_live=True, score=0.5, reason="Anti-spoof model unavailable", signals={})

        # 1. Official MiniFASNetV2 2.7x context crop -> (1, 3, 80, 80) raw [0, 255] BGR float32
        patch = self._crop_context_box(frame_bgr, det.bbox)
        blob = cv2.dnn.blobFromImage(
            patch,
            scalefactor=1.0,
            size=(self.input_size, self.input_size),
            mean=(0.0, 0.0, 0.0),
            swapRB=False,
            crop=False,
        )
        self._net.setInput(blob)
        logits = self._net.forward()[0]

        # Stable softmax
        exp = np.exp(logits - np.max(logits))
        probs = exp / np.sum(exp)
        print_prob = float(probs[0])   # Class 0: Printed photo / paper / mask
        real_prob = float(probs[1])    # Class 1: Real live face
        screen_prob = float(probs[2])  # Class 2: Digital mobile / laptop screen replay

        # 2. Temporal smoothing across last 3 frames per track
        if track is not None:
            hist = self._track_prob_history.setdefault(track.track_id, deque(maxlen=3))
            hist.append((print_prob, real_prob, screen_prob))
            avg_print = sum(p[0] for p in hist) / len(hist)
            avg_real = sum(p[1] for p in hist) / len(hist)
            avg_screen = sum(p[2] for p in hist) / len(hist)
        else:
            avg_print, avg_real, avg_screen = print_prob, real_prob, screen_prob

        # 3. Secondary static-2D-photo check (catches stationary poster mounted at gate)
        is_frozen_static = False
        if track is not None:
            h_img, w_img = frame_bgr.shape[:2]
            fx1, fy1 = max(0, x), max(0, y)
            fx2, fy2 = min(w_img, x + w), min(h_img, y + h)
            if fx2 > fx1 and fy2 > fy1:
                g = cv2.cvtColor(frame_bgr[fy1:fy2, fx1:fx2], cv2.COLOR_BGR2GRAY)
                small = cv2.resize(g, (24, 24), interpolation=cv2.INTER_AREA).astype(np.float32)
                m_hist = self._track_motion_history.setdefault(track.track_id, deque(maxlen=7))
                m_hist.append(small)
                if len(m_hist) >= 6:
                    avg_diff = sum(
                        float(np.mean(np.abs(m_hist[i] - m_hist[i - 1])))
                        for i in range(1, len(m_hist))
                    ) / (len(m_hist) - 1)
                    if avg_diff < 0.85:
                        is_frozen_static = True

        # 4. Natural walking parallax check (helps distinguish real off-angle/group students
        # whose 2.7x crop contains neighbors/walls from stationary printed posters)
        is_naturally_walking = False
        if track is not None and len(track.trajectory) >= 3:
            x0, y0 = track.trajectory[max(0, len(track.trajectory) - 5)]
            x1, y1 = track.trajectory[-1]
            disp = float(np.hypot(x1 - x0, y1 - y0))
            if disp >= 10.0:
                is_naturally_walking = True

        # Decision:
        # - Strict mobile/laptop screen gate: block immediately if screen >= 0.35 or screen > real.
        # - Strict static 2D poster gate: block immediately if frozen static.
        # - Print gate calibrated for real classroom groups & off-angle poses:
        #   block if print >= 0.58, or real < 0.38, or (print > real and not naturally walking with low screen).
        screen_spoof = (avg_screen >= self.screen_block_threshold) or (avg_screen > avg_real)
        print_spoof = (
            (avg_print >= self.print_block_threshold)
            or (avg_real < 0.38)
            or (avg_print > avg_real and not (is_naturally_walking and avg_real >= 0.41 and avg_screen < 0.18))
        )
        is_live = (not screen_spoof) and (not print_spoof) and (not is_frozen_static) and (avg_real >= (0.41 if is_naturally_walking else self.liveness_threshold))

        if track is not None:
            if is_live:
                self._track_spoof_streak[track.track_id] = 0
            else:
                self._track_spoof_streak[track.track_id] = self._track_spoof_streak.get(track.track_id, 0) + 1

        if is_live:
            reason = f"Live person verified ({avg_real:.0%})"
        elif is_frozen_static:
            reason = "Static 2D photo/poster detected"
        elif screen_spoof or avg_screen >= avg_print:
            reason = f"Mobile/laptop screen spoof blocked ({avg_screen:.0%})"
        else:
            reason = f"Printed photo/paper spoof blocked ({avg_print:.0%})"

        return LivenessResult(
            is_live=is_live,
            score=round(avg_real, 3),
            reason=reason,
            signals={
                "real": round(avg_real, 3),
                "screen": round(avg_screen, 3),
                "print": round(avg_print, 3),
            },
        )

    def get_spoof_streak(self, track_id: int) -> int:
        """Returns consecutive spoof frames observed on this track (suppresses 1-frame flicker banners)."""
        return self._track_spoof_streak.get(track_id, 0)

    def prune_stale_tracks(self, active_track_ids: List[int]) -> None:
        """Cleans up history buffers for ended tracks."""
        active = set(active_track_ids)
        for tid in [k for k in self._track_prob_history if k not in active]:
            del self._track_prob_history[tid]
        for tid in [k for k in self._track_motion_history if k not in active]:
            del self._track_motion_history[tid]
        for tid in [k for k in self._track_spoof_streak if k not in active]:
            del self._track_spoof_streak[tid]
