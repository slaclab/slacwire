"""Tests for TMITSurveyMixin (WireScanSuite.run_tmit_survey).

The survey collection, result model and HDF5 I/O live in
``slac_measurements.wires.collection.tmit_survey`` and are tested there.
These tests replace that module with a fake, so they run without
slac-measurements installed (as in CI).
"""

import sys
import tempfile
import types
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

# Same lightweight stubs as test_suite.py, so the suite imports without the
# full accelerator stack. setdefault keeps whichever module registered first.
_fake_reader = types.ModuleType("slac_devices.reader")
_fake_reader.create_wire = MagicMock()
_fake_sm = types.ModuleType("slac_measurements")
_fake_sm_wires = types.ModuleType("slac_measurements.wires")
_fake_sm_scan = types.ModuleType("slac_measurements.wires.scan")
_fake_sm_scan.WireBeamProfileMeasurement = MagicMock()
_fake_sm_analysis = types.ModuleType("slac_measurements.wires.analysis")
_fake_sm_results = types.ModuleType("slac_measurements.wires.analysis.results")
_fake_sm_results.load_from_h5 = MagicMock()
for _mod in (_fake_reader, _fake_sm, _fake_sm_wires, _fake_sm_scan,
             _fake_sm_analysis, _fake_sm_results):
    sys.modules.setdefault(_mod.__name__, _mod)

from slacwire.suite import WireScanSuite  # noqa: E402

_SURVEY_MODULE = "slac_measurements.wires.collection.tmit_survey"
_ANALYSIS_MODULE = "slac_measurements.wires.analysis.analysis"


def _survey_result(timestamp=datetime(2026, 12, 1, 10, 15, 0)):
    return SimpleNamespace(
        collection=SimpleNamespace(
            metadata=SimpleNamespace(wire_name="WS31", timestamp=timestamp)
        ),
        bpms={
            "BPMEM4": SimpleNamespace(error=None),
            "BPMDD": SimpleNamespace(error="no data"),
        },
        save_to_h5=MagicMock(),
    )


@pytest.fixture
def suite_env():
    """WireScanSuite on SC_HXR with every hardware touchpoint mocked."""
    with tempfile.TemporaryDirectory() as tmp:
        with patch.object(WireScanSuite, "_build_view", return_value=MagicMock()):
            suite = WireScanSuite(
                wires=[], outdir=Path(tmp), beampath="SC_HXR", registry=MagicMock()
            )
        suite.show = False
        suite.save_plots = False

        device = SimpleNamespace(
            name="WS31",
            metadata=SimpleNamespace(
                default_detector={"CU": "PMT756", "SC": "LBLM32A"}
            ),
        )
        bpms = {"BPMEM4": object()}
        collection_result = object()
        survey_result = _survey_result()
        collection = MagicMock()
        collection.measure.return_value = collection_result
        collection.survey_result.return_value = survey_result
        analysis_data = MagicMock()
        config = SimpleNamespace(
            jitter_correction=False, charge_normalization=False, toroid=None
        )

        survey_mod = types.ModuleType(_SURVEY_MODULE)
        survey_mod.beampath_bpms = MagicMock(return_value=bpms)
        survey_mod.create_tmit_survey_collection = MagicMock(return_value=collection)
        analysis_mod = types.ModuleType(_ANALYSIS_MODULE)
        analysis_mod.WireMeasurementAnalysis = MagicMock()
        analysis_mod.WireMeasurementAnalysis.return_value.analyze.return_value = (
            analysis_data
        )

        with (
            patch.dict(
                sys.modules, {_SURVEY_MODULE: survey_mod, _ANALYSIS_MODULE: analysis_mod}
            ),
            patch.object(suite, "_get_device", return_value=device),
            patch.object(suite, "_check_scan_speed"),
            patch.object(suite, "_resolve_scope_data_path", return_value=None),
            patch("slacwire.suite._run.get_wire_config", return_value=config),
        ):
            yield SimpleNamespace(
                suite=suite,
                outdir=Path(tmp),
                device=device,
                bpms=bpms,
                collection_result=collection_result,
                survey_result=survey_result,
                get_bpms=survey_mod.beampath_bpms,
                create_collection=survey_mod.create_tmit_survey_collection,
                analysis_cls=analysis_mod.WireMeasurementAnalysis,
                analysis_data=analysis_data,
            )


def test_run_tmit_survey_runs_regular_scan_and_saves_survey(suite_env):
    env = suite_env

    result = env.suite.run_tmit_survey("WS31", retries=1, retry_delay=0.5)

    assert result is env.survey_result
    env.get_bpms.assert_called_once_with("SC_HXR")
    env.create_collection.assert_called_once_with(
        scan_mode="otf",
        beam_profile_device=env.device,
        beampath="SC_HXR",
        bpms=env.bpms,
        retries=1,
        retry_delay=0.5,
    )
    env.analysis_cls.assert_called_once_with(collection_result=env.collection_result)
    env.analysis_cls.return_value.analyze.assert_called_once_with(
        rms_detector="LBLM32A",
        jitter_correction=False,
        charge_normalization=False,
        charge_toroid=None,
    )

    # Regular scan output is unchanged: its own h5 file and registry entry.
    regular_path = env.analysis_data.save_to_h5.call_args.args[0]
    assert regular_path.name.startswith("OTF_WS31_")
    env.suite.registry.log.assert_called_once()
    assert env.suite.registry.log.call_args.kwargs["method"] == "otf"
    assert env.suite.results["WS31"] == [env.analysis_data]

    env.survey_result.save_to_h5.assert_called_once_with(
        env.outdir / "TMITSurvey_WS31_20261201_101500.h5"
    )
    assert env.suite._pending_tmit_survey is None


def test_run_tmit_survey_saves_survey_when_analysis_fails(suite_env):
    env = suite_env
    env.analysis_cls.return_value.analyze.side_effect = RuntimeError("fit failed")

    with pytest.raises(RuntimeError, match="fit failed"):
        env.suite.run_tmit_survey("WS31")

    env.survey_result.save_to_h5.assert_called_once_with(
        env.outdir / "TMITSurvey_WS31_20261201_101500.h5"
    )
    assert env.suite.registry.log.call_args.kwargs["status"] == "error"
    assert env.suite._pending_tmit_survey is None


def test_run_tmit_survey_does_not_write_when_save_is_off(suite_env):
    env = suite_env
    env.suite.save = False

    result = env.suite.run_tmit_survey("WS31")

    assert result is env.survey_result
    env.survey_result.save_to_h5.assert_not_called()


def test_measure_uses_regular_measurement_outside_survey(suite_env):
    env = suite_env
    with patch("slacwire.suite._run.WireBeamProfileMeasurement") as measurement_cls:
        env.suite._measure(env.device, scan_mode="otf", rms_detector="LBLM32A")

    measurement_cls.assert_called_once_with(
        beam_profile_device=env.device, beampath="SC_HXR"
    )
    measurement_cls.return_value.measure.assert_called_once_with(
        scan_mode="otf",
        rms_detector="LBLM32A",
        jitter_correction=False,
        charge_normalization=False,
        charge_toroid=None,
    )
    env.create_collection.assert_not_called()
