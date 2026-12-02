import sys
import tempfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

# test_suite.py puts stub slac_measurements / slac_devices.reader modules in
# sys.modules for the whole session. These tests need the real packages, so
# the fixture below drops the stubs (and anything imported against them),
# imports the real modules, and restores sys.modules when the module ends.
_REIMPORT = (
    "slac_measurements",
    "slac_devices.reader",
    "slacwire.suite",
    "slacwire.tmit_survey",
)


@pytest.fixture(scope="module")
def real():
    with patch.dict(sys.modules):
        for name in list(sys.modules):
            if any(name == p or name.startswith(p + ".") for p in _REIMPORT):
                del sys.modules[name]
        import slac_measurements.wires.collection.base as base
        import slac_measurements.wires.collection.otf as otf
        import slac_measurements.wires.collection.results as results
        import slacwire.suite as suite
        import slacwire.tmit_survey as survey

        yield SimpleNamespace(
            base=base, otf=otf, results=results, suite=suite, survey=survey
        )


def _bpm(control_name="BPMS:LTUH:680", area="LTUH", z=1407.5, data=None, raises=None):
    tmit_buffer = MagicMock(return_value=data, side_effect=raises)
    return SimpleNamespace(
        area=area,
        z_location=z,
        controls_information=SimpleNamespace(control_name=control_name),
        tmit_buffer=tmit_buffer,
    )


def _metadata(real, timestamp=None):
    return real.results.MeasurementMetadata(
        wire_name="WS31",
        buffer_number=7,
        area="LTUH",
        beampath="SC_HXR",
        detectors=["LBLM32A"],
        default_detector="LBLM32A",
        scan_ranges={"x": (100, 200), "y": (300, 400)},
        timestamp=timestamp,
        active_profiles=["x", "y"],
        install_angle=45.0,
    )


def _collection_result(real, timestamp=datetime(2026, 12, 1, 10, 15, 0)):
    return real.results.WireMeasurementCollectionResult(
        raw_data={"WS31": np.arange(5.0), "LBLM32A": np.ones(5)},
        metadata=_metadata(real, timestamp),
    )


def _survey_result(real, collection_result=None):
    survey = real.survey
    return survey.TMITSurveyResult(
        collection=collection_result or _collection_result(real),
        scan_mode="otf",
        wire_z=1409.7,
        configured_upstream=["BPMEM4"],
        configured_downstream=["BPMDD"],
        bpms={
            "BPMEM4": survey.SurveyBPM(
                order=0, area="LTUH", control_name="BPMS:LTUH:680",
                z=1407.5, tmit=np.array([1.0, 2.0, np.nan]),
            ),
            "BPMDD": survey.SurveyBPM(
                order=1, area="DMPH", control_name="BPMS:DMPH:693",
                error="no data",
            ),
        },
    )


# --- read_bpm_tmit ---------------------------------------------------------


def test_read_bpm_tmit_records_data_errors_and_order(real):
    buffer = MagicMock()
    bpms = {
        "BPMA": _bpm("BPMS:A:1", data=np.array([1.0, 2.0, 3.0])),
        "BPMB": _bpm("BPMS:B:1", raises=TypeError("bad read")),
        "BPMC": _bpm("BPMS:C:1", data=np.full(3, np.nan)),
        "BPMD": _bpm("BPMS:D:1", data=None),
    }

    out = real.survey.read_bpm_tmit(buffer, bpms, retries=2, retry_delay=0.5)

    assert list(out) == ["BPMA", "BPMB", "BPMC", "BPMD"]
    assert [b.order for b in out.values()] == [0, 1, 2, 3]
    np.testing.assert_array_equal(out["BPMA"].tmit, [1.0, 2.0, 3.0])
    assert out["BPMA"].error is None
    assert out["BPMA"].control_name == "BPMS:A:1"
    assert out["BPMB"].tmit is None
    assert out["BPMB"].error == "TypeError: bad read"
    assert out["BPMC"].tmit is None and out["BPMC"].error == "no data"
    assert out["BPMD"].tmit is None and out["BPMD"].error == "no data"
    bpms["BPMA"].tmit_buffer.assert_called_once_with(
        buffer, pad=True, retries=2, retry_delay=0.5
    )


# --- collection ------------------------------------------------------------


def test_survey_read_runs_after_regular_read_and_before_release(real):
    calls = []
    buffer = MagicMock()
    buffer.release.side_effect = lambda: calls.append("release")
    bpm = _bpm()
    bpm.tmit_buffer.side_effect = lambda *a, **k: calls.append("tmit") or np.ones(2)

    col = real.survey.TMITSurveyOTFCollection.model_construct(
        survey_bpms={"BPMEM4": bpm},
        survey_retries=0,
        survey_retry_delay=1.0,
        logger=MagicMock(),
    )
    Base = real.base.BaseWireMeasurementCollection
    with (
        patch.object(Base, "_reserve_buffer", return_value=buffer),
        patch.object(Base, "_create_device_dictionary", return_value={}),
        patch.object(Base, "_create_metadata", return_value=_metadata(real)),
        patch.object(real.otf.OTFWireMeasurementCollection, "_run_collection_scan"),
        patch.object(
            Base,
            "_get_data_from_buffer",
            side_effect=lambda: calls.append("regular") or {"WS31": np.arange(2.0)},
        ),
    ):
        result = col.measure()

    assert calls == ["regular", "tmit", "release"]
    assert set(result.raw_data) == {"WS31"}
    np.testing.assert_array_equal(col.survey_bpm_data["BPMEM4"].tmit, [1.0, 1.0])


@pytest.mark.parametrize(
    "cls_name, mode", [("TMITSurveyOTFCollection", "otf"), ("TMITSurveyStepCollection", "step")]
)
def test_survey_result_records_mode_wire_and_configured_set(real, cls_name, mode):
    wire = SimpleNamespace(
        z_location=1409.7,
        metadata=SimpleNamespace(
            tmitloss=SimpleNamespace(upstream=["BPMEM4"], downstream=["BPMDD"])
        ),
    )
    col = getattr(real.survey, cls_name).model_construct(beam_profile_device=wire)
    col._survey_bpm_data = {
        "BPMEM4": real.survey.SurveyBPM(order=0, area="LTUH", control_name="BPMS:LTUH:680")
    }

    survey = col.survey_result(_collection_result(real))

    assert survey.scan_mode == mode
    assert survey.wire_z == 1409.7
    assert survey.configured_upstream == ["BPMEM4"]
    assert survey.configured_downstream == ["BPMDD"]
    assert list(survey.bpms) == ["BPMEM4"]


def test_survey_result_without_configured_set(real):
    wire = SimpleNamespace(z_location=None, metadata=SimpleNamespace(tmitloss=None))
    col = real.survey.TMITSurveyOTFCollection.model_construct(beam_profile_device=wire)

    survey = col.survey_result(_collection_result(real))

    assert survey.configured_upstream is None
    assert survey.configured_downstream is None
    assert survey.bpms == {}


def test_create_tmit_survey_collection_rejects_unknown_mode(real):
    with pytest.raises(ValueError, match="Unknown scan_mode"):
        real.survey.create_tmit_survey_collection(
            scan_mode="fast", beam_profile_device=None, beampath="SC_HXR", bpms={}
        )


# --- HDF5 ------------------------------------------------------------------


def test_h5_round_trip(real):
    original = _survey_result(real)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "survey.h5"
        original.save_to_h5(path)
        loaded = real.survey.load_tmit_survey(path)

    assert loaded.scan_mode == "otf"
    assert loaded.wire_z == 1409.7
    assert loaded.configured_upstream == ["BPMEM4"]
    assert loaded.configured_downstream == ["BPMDD"]
    assert set(loaded.bpms) == {"BPMEM4", "BPMDD"}
    em4, dd = loaded.bpms["BPMEM4"], loaded.bpms["BPMDD"]
    np.testing.assert_array_equal(em4.tmit, [1.0, 2.0, np.nan])
    assert (em4.order, em4.area, em4.z, em4.error) == (0, "LTUH", 1407.5, None)
    assert (dd.order, dd.tmit, dd.z, dd.error) == (1, None, None, "no data")
    meta = loaded.collection.metadata
    assert meta.wire_name == "WS31"
    assert meta.scan_ranges == {"x": (100, 200), "y": (300, 400)}
    assert meta.timestamp == datetime(2026, 12, 1, 10, 15, 0)
    np.testing.assert_array_equal(loaded.collection.raw_data["WS31"], np.arange(5.0))


# --- beampath_bpms ---------------------------------------------------------


def test_beampath_bpms_orders_by_area_then_z(real):
    first_b1 = _bpm(z=1.0)
    areas = {
        "A1": SimpleNamespace(bpm_collection=SimpleNamespace(
            bpms={"B2": _bpm(z=5.0), "BX": _bpm(z=None), "B1": first_b1}
        )),
        "A2": SimpleNamespace(bpm_collection=None),
        # Lower z than A1 (different SumL reference) but downstream of A1.
        "A3": SimpleNamespace(bpm_collection=SimpleNamespace(
            bpms={"B3": _bpm(z=0.5), "B1": _bpm(z=99.0)}
        )),
    }
    with patch(
        "slac_devices.reader.create_beampath",
        return_value=SimpleNamespace(areas=areas),
    ) as create:
        bpms = real.survey.beampath_bpms("SC_HXR")

    create.assert_called_once_with("SC_HXR", device_types={"bpms"})
    assert list(bpms) == ["B1", "B2", "BX", "B3"]
    assert bpms["B1"] is first_b1


def test_beampath_bpms_raises_when_empty(real):
    areas = {"A1": SimpleNamespace(bpm_collection=None)}
    with patch(
        "slac_devices.reader.create_beampath",
        return_value=SimpleNamespace(areas=areas),
    ):
        with pytest.raises(LookupError, match="No BPMs"):
            real.survey.beampath_bpms("SC_HXR")


# --- suite mixin -----------------------------------------------------------


@pytest.fixture
def suite_env(real):
    """WireScanSuite on SC_HXR with every hardware touchpoint mocked."""
    with tempfile.TemporaryDirectory() as tmp:
        WireScanSuite = real.suite.WireScanSuite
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
        bpms = {"BPMEM4": _bpm()}
        collection_result = _collection_result(real)
        survey_result = _survey_result(real, collection_result)
        collection = MagicMock()
        collection.measure.return_value = collection_result
        collection.survey_result.return_value = survey_result
        analysis_data = MagicMock()
        config = SimpleNamespace(
            jitter_correction=False, charge_normalization=False, toroid=None
        )

        with (
            patch.object(suite, "_get_device", return_value=device),
            patch.object(suite, "_check_scan_speed"),
            patch.object(suite, "_resolve_scope_data_path", return_value=None),
            patch("slacwire.suite._run.get_wire_config", return_value=config),
            patch.object(real.survey, "beampath_bpms", return_value=bpms) as get_bpms,
            patch.object(
                real.survey, "create_tmit_survey_collection", return_value=collection
            ) as create_collection,
            patch(
                "slac_measurements.wires.analysis.analysis.WireMeasurementAnalysis"
            ) as analysis_cls,
        ):
            analysis_cls.return_value.analyze.return_value = analysis_data
            yield SimpleNamespace(
                suite=suite,
                outdir=Path(tmp),
                device=device,
                bpms=bpms,
                collection_result=collection_result,
                survey_result=survey_result,
                get_bpms=get_bpms,
                create_collection=create_collection,
                analysis_cls=analysis_cls,
                analysis_data=analysis_data,
            )


def test_run_tmit_survey_runs_regular_scan_and_saves_survey(real, suite_env):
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

    survey_path = env.outdir / "TMITSurvey_WS31_20261201_101500.h5"
    assert survey_path.exists()
    loaded = real.survey.load_tmit_survey(survey_path)
    assert set(loaded.bpms) == {"BPMEM4", "BPMDD"}
    assert env.suite._pending_tmit_survey is None


def test_run_tmit_survey_saves_survey_when_analysis_fails(real, suite_env):
    env = suite_env
    env.analysis_cls.return_value.analyze.side_effect = RuntimeError("fit failed")

    with pytest.raises(RuntimeError, match="fit failed"):
        env.suite.run_tmit_survey("WS31")

    assert (env.outdir / "TMITSurvey_WS31_20261201_101500.h5").exists()
    assert env.suite.registry.log.call_args.kwargs["status"] == "error"
    assert env.suite._pending_tmit_survey is None


def test_run_tmit_survey_does_not_write_when_save_is_off(real, suite_env):
    env = suite_env
    env.suite.save = False

    result = env.suite.run_tmit_survey("WS31")

    assert result is env.survey_result
    assert not list(env.outdir.glob("TMITSurvey_*.h5"))


def test_measure_uses_regular_measurement_outside_survey(real, suite_env):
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
