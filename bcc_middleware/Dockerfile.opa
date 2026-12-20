# OPA sidecar for bcc_middleware (package integrity.*), deployable as its own
# service (e.g. Render `integrity-opa`) next to the bcc-middleware web service.
#
# Build context is the REPOSITORY ROOT (same convention as
# bcc_middleware/Dockerfile), because the policies are copied from
# bcc_middleware/policies. The image/version and server command mirror the
# `opa` service in the root docker-compose.yml; there the shield package
# (`shield/policies/rego/smb.rego` from xibalba-shield) is mounted into the
# same OPA, but a single-repo image cannot bake in another repo's file, so
# this image serves the integrity.* package only. Shield's policy queries
# against /v1/data/shield/policy will fail closed (OPA-unavailable) until an
# OPA image that also carries the shield package is deployed.
FROM openpolicyagent/opa:1.1.0

COPY bcc_middleware/policies /policies

EXPOSE 8181
CMD ["run", "--server", "--addr=0.0.0.0:8181", "/policies"]
