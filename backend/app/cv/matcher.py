"""
In-Memory Vector Gallery and Cosine Similarity Matching Engine.
Performs vectorized BLAS dot products, ambiguity margin evaluation, and unknown face rejection.
Thread-safe execution.
"""

import logging
import threading
from typing import Dict, List, Optional, Tuple, Any
import numpy as np

from backend.app.cv.types import RecognitionMatch

logger = logging.getLogger(__name__)


class StudentTemplate:
    """Enrolled student metadata and precomputed normalized embedding."""
    def __init__(self, student_id: str, roll_number: str, full_name: str, embedding: np.ndarray):
        self.student_id = student_id
        self.roll_number = roll_number
        self.full_name = full_name
        self.embedding = embedding.flatten().astype(np.float32)
        norm = np.linalg.norm(self.embedding)
        if norm > 1e-6:
            self.embedding /= norm


class FaceMatcher:
    """
    In-memory multi-template gallery matcher with cohort Z-score calibration and
    automatic look-alike pairwise separation protection.
    - Supports multiple templates per student (e.g., frontal + alternate angle).
    - Uses two-tier matching (direct strong match OR high-margin/high-Z-score off-angle outlier).
    - Automatically tightens thresholds for known close look-alike student pairs so
      two similar students in the same class are never swapped.
    """

    def __init__(
        self,
        similarity_threshold: float = 0.48,  # Tier-1 direct cosine threshold
        ambiguity_margin: float = 0.110,     # Required separation between 1st and 2nd distinct students
    ):
        self.similarity_threshold = similarity_threshold
        self.ambiguity_margin = ambiguity_margin
        self._lock = threading.Lock()

        # student_id -> list of StudentTemplate (supports 1..4 templates per student)
        self._templates: Dict[str, List[StudentTemplate]] = {}
        self._row_student_ids: List[str] = []
        self._gallery_matrix: Optional[np.ndarray] = None  # Shape: (M, 128)
        # Precomputed max cross-student similarity for each student (look-alike guard)
        self._max_peer_sim: Dict[str, float] = {}

    @property
    def enrolled_count(self) -> int:
        with self._lock:
            return len(self._templates)

    def enroll_student(
        self,
        student_id: str,
        roll_number: str,
        full_name: str,
        embedding: np.ndarray,
        replace: bool = True,
        max_templates_per_student: int = 4,
    ) -> None:
        """Enrolls or updates a student's facial template(s) in the in-memory gallery."""
        with self._lock:
            template = StudentTemplate(student_id, roll_number, full_name, embedding)
            if replace or student_id not in self._templates:
                self._templates[student_id] = [template]
            else:
                existing = self._templates[student_id]
                existing.append(template)
                if len(existing) > max_templates_per_student:
                    existing.pop(0)
            self._rebuild_matrix_unlocked()
            logger.info(f"Enrolled student: {full_name} ({roll_number}). Total gallery size: {len(self._templates)}")

    def remove_student(self, student_id: str) -> bool:
        """Removes all templates for a student from the gallery."""
        with self._lock:
            if student_id in self._templates:
                del self._templates[student_id]
                self._rebuild_matrix_unlocked()
                logger.info(f"Removed student ID {student_id} from gallery. New size: {len(self._templates)}")
                return True
            return False

    def clear(self) -> None:
        """Clears all enrolled templates."""
        with self._lock:
            self._templates.clear()
            self._row_student_ids.clear()
            self._gallery_matrix = None
            self._max_peer_sim.clear()

    def _rebuild_matrix_unlocked(self) -> None:
        """Reconstructs the contiguous NumPy matrix and pairwise look-alike peer map (caller holds _lock)."""
        if not self._templates:
            self._row_student_ids = []
            self._gallery_matrix = None
            self._max_peer_sim = {}
            return

        row_sids: List[str] = []
        embeddings: List[np.ndarray] = []
        for sid, tpl_list in self._templates.items():
            for tpl in tpl_list:
                row_sids.append(sid)
                embeddings.append(tpl.embedding)

        self._row_student_ids = row_sids
        self._gallery_matrix = np.vstack(embeddings).astype(np.float32)

        # Precompute highest cross-student similarity for every student (look-alike safety map)
        self._max_peer_sim = {sid: 0.0 for sid in self._templates}
        if len(self._templates) >= 2:
            sim_mat = np.dot(self._gallery_matrix, self._gallery_matrix.T)
            n_rows = len(row_sids)
            for i in range(n_rows):
                sid_i = row_sids[i]
                best_peer = self._max_peer_sim[sid_i]
                for j in range(n_rows):
                    if row_sids[j] != sid_i:
                        val = float(sim_mat[i, j])
                        if val > best_peer:
                            best_peer = val
                self._max_peer_sim[sid_i] = best_peer

    def match(self, probe_embedding: np.ndarray) -> RecognitionMatch:
        """
        Matches a probe embedding against the enrolled gallery using:
        1. Per-student best-template aggregation (multi-template safe).
        2. Cohort Z-score calibration (suppresses hub/unenrolled false accepts).
        3. Automatic look-alike pair tightening (prevents swapping close classmates).
        4. Two-tier acceptance (direct strong match OR high-margin/high-Z off-angle outlier).
        """
        with self._lock:
            if self._gallery_matrix is None or len(self._row_student_ids) == 0:
                return RecognitionMatch(
                    student_id=None,
                    student_name=None,
                    roll_number=None,
                    similarity_score=0.0,
                    status_label="NO_ENROLLED_STUDENTS",
                )

            probe = probe_embedding.flatten().astype(np.float32)
            norm = float(np.linalg.norm(probe))
            if norm > 1e-6:
                probe /= norm

            # Vectorized cosine similarity dot-product: (M, 128) • (128,) -> (M,)
            raw_sims = np.dot(self._gallery_matrix, probe)

            # Aggregate best similarity per unique student_id
            per_student_best: Dict[str, float] = {}
            for row_idx, sid in enumerate(self._row_student_ids):
                val = float(raw_sims[row_idx])
                prev = per_student_best.get(sid)
                if prev is None or val > prev:
                    per_student_best[sid] = val

            ranked = sorted(per_student_best.items(), key=lambda kv: kv[1], reverse=True)
            best_sid, best_score = ranked[0]
            template = self._templates[best_sid][0]

            if len(ranked) == 1:
                second_score = 0.0
                margin = best_score
                z_score = 0.0
            else:
                second_score = ranked[1][1]
                margin = best_score - second_score
                other_scores = np.array([sc for _, sc in ranked[1:]], dtype=np.float32)
                if len(other_scores) >= 4:
                    mean_other = float(np.mean(other_scores))
                    std_other = max(float(np.std(other_scores)), 0.05)
                    z_score = (best_score - mean_other) / std_other
                else:
                    z_score = 0.0

            has_cohort = len(ranked) >= 5
            peer_sim = self._max_peer_sim.get(best_sid, 0.0)
            top_cand = best_sid if best_score >= 0.36 else None

            # Look-alike safety guard: students who closely resemble a classmate in the
            # gallery (peer_sim >= 0.45) require strictly stronger separation.
            if peer_sim >= 0.45:
                min_direct = max(self.similarity_threshold, peer_sim + 0.03)
                min_margin = max(self.ambiguity_margin, 0.145)
                tier1_ok = (
                    best_score >= min_direct
                    and margin >= min_margin
                    and (not has_cohort or z_score >= 3.0)
                )
                tier2_ok = False
            else:
                # Tier 1: Clear frontal / direct match
                tier1_ok = (
                    best_score >= self.similarity_threshold
                    and margin >= self.ambiguity_margin
                    and (not has_cohort or z_score >= 2.8)
                )
                # Tier 2: Off-angle / walking-past unmistakable outlier
                # (lower raw score allowed ONLY when margin & Z-score are overwhelmingly clear!)
                tier2_floor = max(0.45, self.similarity_threshold - 0.08)
                tier2_ok = (
                    best_score >= tier2_floor
                    and margin >= (self.ambiguity_margin + 0.035)
                    and (not has_cohort or z_score >= 3.6)
                )

            if tier1_ok or tier2_ok:
                return RecognitionMatch(
                    student_id=template.student_id,
                    student_name=template.full_name,
                    roll_number=template.roll_number,
                    similarity_score=best_score,
                    second_best_score=second_score,
                    margin=margin,
                    z_score=round(z_score, 2),
                    top_candidate_id=best_sid,
                    is_confident_match=True,
                    is_ambiguous=False,
                    status_label="CONFIRMED",
                )

            # Ambiguous (close candidate, needs more frames or clearer angle)
            if best_score >= max(0.38, self.similarity_threshold - 0.10):
                return RecognitionMatch(
                    student_id=template.student_id,
                    student_name=template.full_name,
                    roll_number=template.roll_number,
                    similarity_score=best_score,
                    second_best_score=second_score,
                    margin=margin,
                    z_score=round(z_score, 2),
                    top_candidate_id=top_cand,
                    is_confident_match=False,
                    is_ambiguous=True,
                    status_label="AMBIGUOUS",
                )

            return RecognitionMatch(
                student_id=None,
                student_name=None,
                roll_number=None,
                similarity_score=best_score,
                second_best_score=second_score,
                margin=margin,
                z_score=round(z_score, 2),
                top_candidate_id=top_cand,
                is_confident_match=False,
                is_ambiguous=False,
                status_label="UNKNOWN",
            )
