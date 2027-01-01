# Everyday commands. The Python core is stdlib-only; the widget needs macOS + Xcode command-line tools.
PY ?= python3

.PHONY: test selftest check sweep dashboard widget

test:             ## unit tests (offline; they use a temporary project folder)
	$(PY) -m unittest discover -s tests -t . -v

selftest:         ## the built-in --selftest of each tool
	@for f in $$(grep -l -- "--selftest" tools/*.py); do echo "== $$f"; $(PY) $$f --selftest || exit 1; done

check: selftest test  ## what CI runs for Python
	$(PY) -m compileall -q tools resume tests

sweep:            ## one sweep (locked, logs to data/sweep.out)
	RADAR_PYTHON=$(PY) zsh tools/run_sweep.sh

dashboard:
	$(PY) tools/build_dashboard.py

widget:           ## build widget/InternRadar.app (macOS only)
	zsh widget/build.sh
