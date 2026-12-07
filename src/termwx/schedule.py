"""Refresh intervals (seconds) shared by the TUI and the headless web hub."""

WEATHER_EVERY = 600
ALERTS_EVERY = 120
SPACE_EVERY = 300
# Aviation products refresh independently; station metadata only on location/station change.
METAR_EVERY = 300
TAF_EVERY = 600
HAZARDS_EVERY = 300  # SIGMET / G-AIRMET / CWA and PIREPs
WINDS_EVERY = 1800  # FD winds aloft are issued four times a day
AFD_EVERY = 1200
SATS_CHECK_EVERY = 60  # is a TLE update due? (the interval itself is config.sats.tle_refresh_hours)
PASSES_EVERY = 300  # recompute the 24 h pass predictions
