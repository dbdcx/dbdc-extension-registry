<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="misc/logo/wordmark-dark-theme.svg">
    <img src="misc/logo/wordmark-light-theme.svg" alt="Database.com" width="320">
  </picture>
</p>
<p align="center"><strong>Extension Registry</strong></p>

---

The registry of [dbdcx](https://github.com/dbdcx/dbdc-extension-sdk) extensions. `dbdc-extensions.yaml` lists the
extensions, `extensions/<name>.yaml` their builds. Pull requests add builds, and every push to `main` publishes them to
R2, with Parquet files that list them for the [hub](https://github.com/dbdcx/dbdc-extension-hub) and other clients.

```sh
./registry.py add dbdcx-tpch release 0.0.2   # a release
./registry.py add dbdcx-tpch main            # the newest build of main
./registry.py check origin/main              # verifies the new builds, as the check of pull requests
```

[The registry](docs/registry.md) has the channels, the formats, the Parquet schemas, publishing and the setup.
