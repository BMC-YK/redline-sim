# tests

Repo-level black-box tests that exercise the whole system from outside. api holds tests that call the control plane's HTTP endpoints; e2e holds Playwright tests that click through the web app's screens for each MMF. Unit tests live next to the code they test (for example control-plane/tests).
