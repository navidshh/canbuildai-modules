Put extra CA certificates (`*.crt`, PEM) here before building the image. They are appended to the system trust store.

The NRCan landing zone inspects outbound TLS, so the deployed image needs the landing-zone CA bundle, stored at
`s3://openstudio-config-765017559068/certs/nrcan-ca-certificates.crt` (bucket from `infrastructure/openstudio/github-ci-role.yaml`).
CI and `infrastructure/openstudio/deploy.ps1` download it automatically. `*.crt` files are git-ignored.
