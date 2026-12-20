# Changelog

## 0.1.0

First release, for Inspect AI 0.3.298 and later in the 0.3 line.

- The `capsulate` sandbox: each sample runs in its own Capsulate capsule, a KVM virtual machine, launched when the
  sample starts and destroyed when it ends. Passes Inspect's own sandbox self-check.
- Commands run as jobs inside the capsule, so they may run longer than one API call; a timeout stops the command's
  whole process group. Large stdin, output and files go through the files API in parts.
- Tasks with a `Dockerfile` or compose file run with Docker inside the capsule, the default service reached with
  `docker exec`; the images are built once per task and samples start from a snapshot of them.
- The concurrency default is the team's capsule limit; `inspect sandbox cleanup capsulate` removes what an
  interrupted eval left.
- Licensed under MIT.
