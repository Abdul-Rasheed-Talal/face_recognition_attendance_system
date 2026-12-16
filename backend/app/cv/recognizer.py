"""
Face Alignment and Feature Extraction Engine using OpenCV SFace (ONNX CPU).
Warp-aligns cropped faces to canonical 112x112 coordinates and produces 128-d L2-normalized feature embeddings.
"""

import os
import logging
import threading
from typing import Tuple, Optional
import cv2
import numpy as np

from backend.app.cv.types import DetectedFace, FacialLandmarks

logger = logging.getLogger(__name__)


class SFaceFeatureExtractor:
    """
    OpenCV SFace feature extractor running on CPU.
    Performs 5-point landmark affine alignment and generates 128-d embeddings.
    Thread-safe execution.
    """

    def __init__(self, model_path: str):
        if not os.path.exists(model_path):
            raise FileNotFoundError(f"SFace ONNX model not found at: {model_path}")

        self.model_path = model_path
        self._lock = threading.Lock()
        self._clahe = cv2.createCLAHE(clipLimit=1.8, tileGridSize=(4, 4))
        self.recognizer = cv2.FaceRecognizerSF.create(
            model=self.model_path,
            config="",
            backend_id=cv2.dnn.DNN_BACKEND_OPENCV,
            target_id=cv2.dnn.DNN_TARGET_CPU,
        )
        logger.info(f"SFace feature extractor initialized from {model_path} on CPU")

    def _normalize_lighting_if_needed(self, aligned_face: np.ndarray) -> np.ndarray:
        """
        Applies gentle LAB-luminance CLAHE only when the doorway face is strongly
        backlit/dark or unevenly side-lit (leaves normal well-lit faces untouched).
        """
        lab = cv2.cvtColor(aligned_face, cv2.COLOR_BGR2LAB)
        l_ch, a_ch, b_ch = cv2.split(lab)
        mean_l = float(np.mean(l_ch))
        left_l = float(np.mean(l_ch[:, :56]))
        right_l = float(np.mean(l_ch[:, 56:]))

        if mean_l < 72.0 or mean_l > 215.0 or abs(left_l - right_l) > 32.0:
            l_eq = self._clahe.apply(l_ch)
            # Blend 55% equalized + 45% original so natural skin tone/contrast stays intact
            l_blend = cv2.addWeighted(l_eq, 0.55, l_ch, 0.45, 0)
            merged = cv2.merge((l_blend, a_ch, b_ch))
            return cv2.cvtColor(merged, cv2.COLOR_LAB2BGR)
        return aligned_face

    def align_and_crop(self, frame: np.ndarray, detected_face: DetectedFace) -> np.ndarray:
        """
        Aligns the detected face using its 5 facial landmarks and warps to canonical 112x112.
        """
        if frame is None or frame.size == 0:
            raise ValueError("Invalid frame supplied for face alignment")

        with self._lock:
            raw_det = detected_face.raw_yunet_output
            aligned = self.recognizer.alignCrop(frame, raw_det)
            return aligned

    def align_crop_raw(self, frame: np.ndarray, raw_yunet_output: np.ndarray) -> np.ndarray:
        """
        Thread-safe alignment and crop using raw YuNet detection array (15 floats).
        """
        if frame is None or frame.size == 0:
            raise ValueError("Invalid frame supplied for face alignment")
        with self._lock:
            return self.recognizer.alignCrop(frame, raw_yunet_output)

    def extract_embedding(self, aligned_face: np.ndarray) -> np.ndarray:
        """
        Extracts 128-dimensional L2-normalized feature embedding from an aligned 112x112 face.
        """
        if aligned_face is None or aligned_face.shape[:2] != (112, 112):
            raise ValueError(f"Input face must be aligned 112x112, got shape {aligned_face.shape if aligned_face is not None else None}")

        with self._lock:
            raw_feature = self.recognizer.feature(aligned_face)
            feature = raw_feature.flatten().astype(np.float32)

            norm = np.linalg.norm(feature)
            if norm > 1e-6:
                feature /= norm

            return feature

    def extract_embedding_robust(self, aligned_face: np.ndarray, yaw_ratio: float = 0.0) -> np.ndarray:
        """
        Pose- & lighting-robust embedding extraction for live doorway recognition:
        - Normalizes harsh doorway backlighting/side-shadows when detected.
        - For noticeably off-angle faces (yaw_ratio >= 0.25), blends a horizontal-flip TTA
          embedding (0.72 * orig + 0.28 * flip) to recover occluded cheek/side structure
          while staying fully compatible with existing canonical enrolled templates.
        """
        if aligned_face is None or aligned_face.shape[:2] != (112, 112):
            raise ValueError(f"Input face must be aligned 112x112, got shape {aligned_face.shape if aligned_face is not None else None}")

        norm_face = self._normalize_lighting_if_needed(aligned_face)
        emb = self.extract_embedding(norm_face)

        if yaw_ratio >= 0.25:
            flipped = cv2.flip(norm_face, 1)
            emb_flip = self.extract_embedding(flipped)
            blended = 0.72 * emb + 0.28 * emb_flip
            n = float(np.linalg.norm(blended))
            if n > 1e-6:
                blended /= n
            return blended.astype(np.float32)

        return emb

    def compute_similarity(self, embedding_a: np.ndarray, embedding_b: np.ndarray) -> float:
        """
        Computes cosine similarity between two 128-d embeddings.
        Values range from -1.0 to 1.0 (typical match threshold ~0.363).
        """
        return float(np.dot(embedding_a, embedding_b))
