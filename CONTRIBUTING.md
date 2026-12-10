# Contributing

Open an issue for a reproducible problem or proposed change. Include the distribution, package version, proxy mode and redacted steps. Keep credentials, private keys, production hostnames, raw host captures and personal data out of issues and fixtures. Contributions are licensed under Apache-2.0.

Create a branch from main and open a pull request. Describe the user-visible behavior and the checks you ran. Preserve existing API contracts across compatible releases. Update the changelog, API reference and installation guide when their contracts change. Use fixtures for provider and authenticator tests.

On Ubuntu 26.04 install git, python3, python3-fido2, python3-dnspython, dpkg-dev, promtool and nodejs, then run:

```sh
./install.sh --check
node --check web/app.js
node --check web/account.js
bash -n backup/hp-z4-monitor-backup.sh
```

Rehearse lifecycle or HTTPS changes on a disposable systemd machine. Exercise a first install, an upgrade, both proxy types where affected, loss and restoration of the route, and removal. For account changes test a fresh browser session, passkey enrollment and login, revocation and last-method protection.

The scrape tests run `promtool check metrics` on CPU-only, Intel, mixed-GPU and missing-sensor fixtures. When deliberately adding a metric, review its name, type, unit and labels against the reference and update the mixed-host fixture.

## Package lifecycle CI

Every pull request, push to main and release tag runs two independent jobs on fresh GitHub-hosted Ubuntu 26.04 systemd VMs. The fresh job installs, starts, removes and purges the candidate. The upgrade job starts from the highest strictly older package in the signed public archive, installs the transition package, verifies an existing history point after upgrade, and checks the same removal contracts. When a PR keeps the current version, the baseline is the release before that version. Each job tests the exact package artifacts using a local APT archive and a disposable signing key. After purge, the fresh job also runs the checkout’s piped bootstrap under sudo in a terminal and verifies installation from the public signed archive. Both jobs must pass for publication. The release key is used only in the publishing job.

## Releases

Maintain VERSION, the upstream portion of packaging/control, OpenAPI info.version, CHANGELOG.md and docs/releases/vVERSION.md together. Use a major version for incompatible API/authentication changes, a minor version for compatible features and a patch for compatible fixes. Tag the reviewed commit with vVERSION and push the tag. The release workflow tests and builds the package, signs the APT index with the repository-specific signing subkey, updates the apt branch and publishes the .deb and SHA256SUMS on GitHub Releases. Key rollover requires publishing the new public key and updating the pinned installer fingerprint. Keep the primary secret key under separate administrator custody.

For browser acceptance, use an unclaimed disposable system with the managed HTTPS endpoint, a Playwright installation, Chromium and WebKit. Run `MONITOR_DISPOSABLE=1 MONITOR_TEST_URL=https://monitor.example.org/monitor/ node tests/browser.cjs` as an operator able to read the test setup code. The test claims the account, changes its sign-in methods, creates/revokes a token and exercises tabs. An alternate Playwright module path, Chromium executable and WebKit launcher can be set using PLAYWRIGHT_MODULE, CHROME and WEBKIT.

## CPU sensor fixtures

The tests create synthetic hwmon trees using the documented coretemp and k10temp layouts. For a hardware report, include the CPU model, kernel version, driver, sensor labels and readings from the same refresh. Read `name`, `temp*_label` and `temp*_input` for the relevant devices under `/sys/class/hwmon/hwmon*/`. Report the final PCI or platform device name from the `device` link. Include a same-time `sensors` comparison when available. Label fixtures as synthetic or hardware-derived and redact hostnames and unrelated devices.
