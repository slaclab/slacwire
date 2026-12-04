# TMIT Loss BPM set selection

Record of how the TMIT Loss BPM sets in `slac-db` (`wire_area_metadata.yaml`,
`tmitloss.upstream` / `tmitloss.downstream`) were chosen.

- `select_tmitloss_bpms.py`: selection script. The algorithm is in its docstring.
- `<YYYY-MM-DD>/`: one folder per survey campaign.
  - `summary.md`: surveys used, the chosen set per area, and the reasoning.
  - `all_surveys.txt`: full script output for every survey.
  - `beam_size_plots/`: supporting plots.

## Running

Take surveys with `WireScanSuite.run_tmit_survey`. It writes
`TMITSurvey_<wire>_<stamp>.h5` files, readable with
`slac_measurements.wires.collection.tmit_survey.load_tmit_survey`. Then, from
the slacwire repo root:

```bash
python tmitloss_selection/select_tmitloss_bpms.py "<dir>"/TMITSurvey_*.h5 > tmitloss_selection/<date>/all_surveys.txt
```

The survey `.h5` files are not tracked here (about 3 MB each). Each campaign's
`summary.md` says where they are stored.
