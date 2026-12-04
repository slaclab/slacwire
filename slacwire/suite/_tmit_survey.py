from __future__ import annotations

import logging
from dataclasses import dataclass

logger = logging.getLogger("wire_scan_logger")


@dataclass
class _PendingSurvey:
    """Inputs and output of the survey scan currently in progress."""

    bpms: dict
    retries: int
    retry_delay: float
    result: object | None = None


class TMITSurveyMixin:
    """Run a regular wire scan that also records TMIT from every BPM.

    ``run_tmit_survey`` runs ``run_single`` unchanged: same config, speed
    check, analysis, HDF5 file, plots and registry entry. While it runs,
    ``_measure`` swaps in a collection that also reads TMIT from every BPM
    on the beampath. The data is saved as a separate
    ``TMITSurvey_<wire>_<stamp>.h5`` file in ``outdir``.

    This mixin must come before ``RunMixin`` in ``WireScanSuite``'s bases,
    so that its ``_measure`` runs first.
    """

    def run_tmit_survey(
        self,
        wire: str,
        scan_mode: str | None = None,
        rms_detector: str | None = None,
        jitter_correction: bool | None = None,
        charge_normalization: bool | None = None,
        charge_toroid: str | None = None,
        retries: int = 0,
        retry_delay: float = 1.0,
    ):
        """Run a regular scan of ``wire`` and record TMIT from every BPM.

        Args:
            wire, scan_mode, rms_detector, jitter_correction,
            charge_normalization, charge_toroid: As for ``run_single``.
            retries: Re-fetch attempts per survey BPM if its data is short.
                The regular devices are read first with their own retries,
                so the buffer has normally settled by then.
            retry_delay: Seconds between re-fetch attempts.

        Returns:
            TMITSurveyResult with the scan's collection data and per-BPM TMIT.
            Also written to ``outdir`` if ``save`` is True. If the scan fails
            after the buffer was read (e.g. during analysis or plotting), the
            survey is still saved before the error is re-raised.
        """
        from slac_measurements.wires.collection.tmit_survey import beampath_bpms

        pending = _PendingSurvey(
            bpms=beampath_bpms(self.beampath),
            retries=retries,
            retry_delay=retry_delay,
        )
        self._pending_tmit_survey = pending
        try:
            self.run_single(
                wire=wire,
                scan_mode=scan_mode,
                rms_detector=rms_detector,
                jitter_correction=jitter_correction,
                charge_normalization=charge_normalization,
                charge_toroid=charge_toroid,
            )
        except Exception:
            if pending.result is not None:
                try:
                    self._save_tmit_survey(pending.result)
                except Exception:
                    logger.exception("Could not save TMIT survey after scan failure.")
            raise
        finally:
            self._pending_tmit_survey = None

        self._save_tmit_survey(pending.result)
        return pending.result

    def _measure(
        self,
        device,
        scan_mode: str,
        rms_detector: str | None = None,
        jitter_correction: bool = False,
        charge_normalization: bool = False,
        charge_toroid: str | None = None,
    ):
        """Use the survey collection while ``run_tmit_survey`` is running.

        Otherwise defer to ``RunMixin._measure``. The survey path mirrors
        ``WireBeamProfileMeasurement.measure``: collect, then analyze.
        """
        pending = getattr(self, "_pending_tmit_survey", None)
        if pending is None:
            return super()._measure(
                device,
                scan_mode=scan_mode,
                rms_detector=rms_detector,
                jitter_correction=jitter_correction,
                charge_normalization=charge_normalization,
                charge_toroid=charge_toroid,
            )

        from slac_measurements.wires.analysis.analysis import WireMeasurementAnalysis
        from slac_measurements.wires.collection.tmit_survey import (
            create_tmit_survey_collection,
        )

        collection = create_tmit_survey_collection(
            scan_mode=scan_mode,
            beam_profile_device=device,
            beampath=self.beampath,
            bpms=pending.bpms,
            retries=pending.retries,
            retry_delay=pending.retry_delay,
        )
        collection_result = collection.measure()
        pending.result = collection.survey_result(collection_result)

        analysis = WireMeasurementAnalysis(collection_result=collection_result)
        return analysis.analyze(
            rms_detector=rms_detector,
            jitter_correction=jitter_correction,
            charge_normalization=charge_normalization,
            charge_toroid=charge_toroid,
        )

    def _save_tmit_survey(self, survey):
        """Write ``survey`` to ``outdir`` if saving is on; return the path."""
        if not self.save:
            return None
        meta = survey.collection.metadata
        stamp = meta.timestamp.strftime("%Y%m%d_%H%M%S") if meta.timestamp else self._stamp()
        path = self.outdir / f"TMITSurvey_{meta.wire_name}_{stamp}.h5"
        survey.save_to_h5(path)
        n_ok = sum(1 for b in survey.bpms.values() if b.error is None)
        logger.info("TMIT survey saved to %s (%d of %d BPMs with data).", path, n_ok, len(survey.bpms))
        print(f"TMIT survey: {path} ({n_ok}/{len(survey.bpms)} BPMs with data)")
        return path
