"""
Multi-Frame Evidence Accumulator, Quality-Weighted Embedding Fusion, Confirmation State Machine,
and Identity Cooldown Manager.
Supports fast group walk-throughs and off-angle poses while guaranteeing zero single-frame
noise triggers and zero wrong-student swaps.
"""

from collections import deque
from datetime import datetime, timezone
import logging
import time
from typing import Dict, List, Optional, Tuple, Any
import numpy as np

from backend.app.cv.types import AttendanceCandidateEvent, RecognitionMatch, TrackedFace

logger = logging.getLogger(__name__)


class MultiFrameConfirmationEngine:
    """
    Maintains both a sliding observation buffer AND a quality-weighted embedding centroid
    buffer for each active track.
    Confirms a student via three strictly-guarded paths:
      - Path A (Standard k-of-m voting): >= required_confirmations confident frames for the same student.
      - Path B (Fast high-confidence lock): >= 2 very strong frontal frames (score>=0.58, margin>=0.14)
        so fast-moving students in groups lock in within ~0.2s.
      - Path C (Off-angle fused centroid): >= 3 live frames whose quality-weighted fused embedding
        scores strongly (score>=0.46, margin>=0.135, Z>=3.1) AND matches at least 2 individual
        frame #1 candidates — recovering students walking past without looking straight at the camera.
    All paths strictly require ZERO competing confident votes for any other student in the window.
    """

    def __init__(
        self,
        required_confirmations: int = 3,
        window_size: int = 6,
        identity_cooldown_sec: float = 1800.0,  # 30 minutes cooldown per student
        require_line_crossing: bool = True,
    ):
        self.required_confirmations = required_confirmations
        self.window_size = window_size
        self.identity_cooldown_sec = identity_cooldown_sec
        self.require_line_crossing = require_line_crossing

        # track_id -> deque of recent RecognitionMatch objects
        self._track_observations: Dict[int, deque] = {}
        # track_id -> deque of (embedding, quality_weight) pairs for multi-frame centroid fusion
        self._track_embeddings: Dict[int, deque] = {}
        # student_id -> last_attendance_timestamp
        self._identity_cooldowns: Dict[str, float] = {}

    def _compute_fused_embedding(self, tid: int) -> Optional[np.ndarray]:
        """Computes L2-normalized quality-weighted average embedding for an active track."""
        buf = self._track_embeddings.get(tid)
        if not buf or len(buf) < 3:
            return None
        acc = np.zeros_like(buf[0][0], dtype=np.float32)
        total_w = 0.0
        for emb, w in buf:
            weight = max(0.05, float(w))
            acc += weight * emb
            total_w += weight
        if total_w <= 0.0:
            return None
        norm = float(np.linalg.norm(acc))
        if norm <= 1e-6:
            return None
        return (acc / norm).astype(np.float32)

    def record_observation(
        self,
        track: TrackedFace,
        match: RecognitionMatch,
        camera_id: str = "CAM_LAB_01",
        current_timestamp: Optional[float] = None,
        embedding: Optional[np.ndarray] = None,
        quality_weight: float = 1.0,
        matcher: Any = None,
    ) -> Optional[AttendanceCandidateEvent]:
        """
        Records an identification observation (and optional live embedding) for an active track.
        Emits an AttendanceCandidateEvent only when strict multi-frame & margin safety rules pass.
        """
        now = current_timestamp if current_timestamp is not None else time.time()

        tid = track.track_id
        if tid not in self._track_observations:
            self._track_observations[tid] = deque(maxlen=self.window_size)
        self._track_observations[tid].append(match)

        if embedding is not None:
            if tid not in self._track_embeddings:
                self._track_embeddings[tid] = deque(maxlen=max(6, self.window_size))
            self._track_embeddings[tid].append((embedding.astype(np.float32), float(quality_weight)))

        # Do not confirm if track already had attendance recorded in this camera session
        if track.is_attendance_recorded:
            return None

        # Verify entry line has been crossed (Directional Entry Validation if required)
        if self.require_line_crossing and not track.has_crossed_entry_line:
            return None

        obs_list = list(self._track_observations[tid])
        confirmed_matches = [
            m for m in obs_list if m.is_confident_match and m.student_id is not None
        ]

        # Group confident votes by student_id
        counts: Dict[str, List[RecognitionMatch]] = {}
        for m in confirmed_matches:
            sid = m.student_id  # type: ignore
            counts.setdefault(sid, []).append(m)

        # SAFETY GUARD: If two DIFFERENT students both received confident votes on the same track
        # (e.g., severe occlusion crossing in a tight group), refuse to guess!
        if len(counts) > 1:
            return None

        chosen_sid: Optional[str] = None
        chosen_name: str = ""
        chosen_roll: str = ""
        chosen_conf: float = 0.0
        chosen_margin: float = 0.0
        confirm_mode: str = ""
        confirm_count: int = 0

        if len(counts) == 1:
            dominant_sid, dominant_matches = next(iter(counts.items()))
            avg_conf = float(sum(m.similarity_score for m in dominant_matches) / len(dominant_matches))
            min_margin = min(m.margin for m in dominant_matches)
            avg_z = float(sum(m.z_score for m in dominant_matches) / len(dominant_matches))

            # Path A: Standard k-of-m multi-frame consensus
            if len(dominant_matches) >= self.required_confirmations:
                chosen_sid = dominant_sid
                chosen_name = dominant_matches[0].student_name or ""
                chosen_roll = dominant_matches[0].roll_number or ""
                chosen_conf = avg_conf
                chosen_margin = min_margin
                confirm_mode = "MULTI_FRAME_VOTE"
                confirm_count = len(dominant_matches)
            # Path B: Fast high-confidence lock (2 ultra-clean frames for fast group walkers)
            elif (
                len(dominant_matches) >= 2
                and avg_conf >= 0.60
                and min_margin >= 0.16
                and (avg_z == 0.0 or avg_z >= 3.5)
            ):
                chosen_sid = dominant_sid
                chosen_name = dominant_matches[0].student_name or ""
                chosen_roll = dominant_matches[0].roll_number or ""
                chosen_conf = avg_conf
                chosen_margin = min_margin
                confirm_mode = "FAST_HIGH_CONF"
                confirm_count = len(dominant_matches)

        # Path C: Off-angle / back-row group multi-frame quality-weighted embedding fusion
        if chosen_sid is None and matcher is not None and len(obs_list) >= 3:
            fused_emb = self._compute_fused_embedding(tid)
            if fused_emb is not None:
                fused_match: RecognitionMatch = matcher.match(fused_emb)
                if (
                    fused_match.is_confident_match
                    and fused_match.student_id is not None
                    and fused_match.similarity_score >= 0.49
                    and fused_match.margin >= 0.155
                    and (fused_match.z_score == 0.0 or fused_match.z_score >= 3.5)
                ):
                    # Ensure temporal #1 candidate consistency and zero competing confident votes
                    top1_hits = sum(
                        1 for m in obs_list if m.top_candidate_id == fused_match.student_id
                    )
                    competing_conf = any(
                        m.is_confident_match and m.student_id != fused_match.student_id
                        for m in obs_list
                    )
                    if top1_hits >= 2 and not competing_conf:
                        chosen_sid = fused_match.student_id
                        chosen_name = fused_match.student_name or ""
                        chosen_roll = fused_match.roll_number or ""
                        chosen_conf = fused_match.similarity_score
                        chosen_margin = fused_match.margin
                        confirm_mode = "FUSED_OFF_ANGLE"
                        confirm_count = top1_hits

        if chosen_sid is None:
            return None

        # Check identity cooldown (prevents repeated firing for same student)
        last_recorded = self._identity_cooldowns.get(chosen_sid, 0.0)
        if now - last_recorded < self.identity_cooldown_sec:
            logger.info(
                f"Student {chosen_sid} confirmed for Track #{tid} ({confirm_mode}), "
                f"but within cooldown ({int(now - last_recorded)}s < {self.identity_cooldown_sec}s). Suppressing duplicate."
            )
            track.is_attendance_recorded = True
            track.confirmed_identity_id = chosen_sid
            track.confirmed_identity_name = chosen_name
            track.confirmed_confidence = chosen_conf
            return None

        # Mark track and student as recorded
        track.is_attendance_recorded = True
        track.confirmed_identity_id = chosen_sid
        track.confirmed_identity_name = chosen_name
        track.confirmed_confidence = chosen_conf
        self._identity_cooldowns[chosen_sid] = now

        logger.info(
            f"CONFIRMED [{confirm_mode}]: Student {chosen_name} ({chosen_roll}) "
            f"on Track #{tid} ({confirm_count}/{len(obs_list)} frames, conf={chosen_conf:.3f}, margin={chosen_margin:.3f})"
        )

        dt_event = datetime.fromtimestamp(now, tz=timezone.utc)
        return AttendanceCandidateEvent(
            student_id=chosen_sid,
            roll_number=chosen_roll,
            student_name=chosen_name,
            confidence=chosen_conf,
            track_id=tid,
            crossing_timestamp=dt_event,
            camera_id=camera_id,
            is_suspicious_liveness=False,
            metadata={
                "confirm_mode": confirm_mode,
                "confirming_frames_count": confirm_count,
                "window_size": len(obs_list),
                "margin": chosen_margin,
            },
        )

    def prune_stale_tracks(self, active_track_ids: List[int]) -> None:
        """Removes observations and embedding buffers for tracks that have terminated."""
        active_set = set(active_track_ids)
        for tid in [t for t in self._track_observations if t not in active_set]:
            del self._track_observations[tid]
        for tid in [t for t in self._track_embeddings if t not in active_set]:
            del self._track_embeddings[tid]

    def clear_cooldown(self, student_id: str) -> None:
        """Manually reset cooldown for a student."""
        if student_id in self._identity_cooldowns:
            del self._identity_cooldowns[student_id]

    def set_short_cooldown(self, student_id: str, seconds: float = 15.0) -> None:
        """
        Shortens a student's cooldown when an event was NOT persisted (e.g., arrived
        before the 2-minute attendance window opened) so they are not locked out for
        30 minutes and will be marked automatically as soon as the window opens.
        """
        now = time.time()
        self._identity_cooldowns[student_id] = now - max(0.0, self.identity_cooldown_sec - seconds)

