<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="misc/logo/banner-dark-theme.svg">
    <img src="misc/logo/banner-light-theme.svg" alt="dbdcx" width="180">
  </picture>
</p>
<p align="center"><strong>Registry</strong></p>

---

The registry of [dbdcx](https://github.com/dbdcx/dbdc-extension-sdk) extensions. `dbdc-extensions.yaml` lists the
extensions, `extensions/<name>.yaml` their builds. Pull requests add builds, and every push to `main` publishes them to
R2, with a [Parquet index](https://extensions.dbdcx.dev/dbdcx-extensions.parquet) for the
[hub](https://github.com/dbdcx/dbdc-extension-hub) and other clients.

```sh
./registry.py add tpch release 0.0.3         # a release
./registry.py add tpch main                  # the newest build of main
./registry.py check origin/main              # verifies the new builds, as the check of pull requests
```

[The registry](docs/registry.md) has the channels, the formats, the Parquet schemas, publishing and the setup.
