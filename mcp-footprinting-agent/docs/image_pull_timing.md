# Image timing and the full pull

This guide is `footprint://guide/image-pull-timing`. Read it before choosing a caller, estimating image download time, or pulling container images, when the `image-pull-timing` index route matches. The same caveats are on `plan_request`, `pull_container_images`, and `run_setup_environment`.

`strategy` is the method category: motif-agnostic or motif-informed. Passing it to `plan_request` does not write a caller into the plan, and that call does not measure image downloads.

The user names one caller. The next `plan_request` includes that caller and `confirm` omitted or false. The server then probes every image that caller will pull.

## Short probe

For each missing image the server tries `docker.io`, then each configured mirror, including the built-in mirror. It uses the same short `apptainer pull` the download uses. The first route whose pull starts is that image's route. The server samples the pull, stops it, and deletes the temporary file.

The script waits at most thirty seconds for the pull to start, then samples until about 1 MiB arrives or fifteen seconds pass. It finishes inside the 50 second probe timeout so `plan_request` returns the measurement.

Each image row then has:

- the route
- the measured speed
- the estimated time, locked image size divided by that speed

A sample under 1 MiB still has a time. When another image on that same route reached 1 MiB, the short sample uses that speed. Otherwise it uses its own short-sample speed. A pull that started but transferred no bytes uses the planned transfer rate. An image has no estimate only when every route failed to start, and the row names each failed route.

Do not start `apptainer pull` from the session, and do not write a probe script. The numbers are on the `plan_request` result.

## Full pull

The short probe does not leave a SIF. The full pull runs after the user confirms that plan: `plan_request(confirm=True)`, then environment setup through `run_setup_environment`, which calls `pull_container_images` for the images on that plan.

Before confirmation the server only reports the probe. After confirmation setup tries the planned route first. If that pull fails, the same run tries `docker.io` and then each configured mirror. A route that connected but had no time estimate is still tried. When every probe failed, the plan warns and that image has no time estimate; after confirmation the pull still tries those routes. A missing confirmation asks the user. It does not start the pull.

Naming the caller does not confirm the run. A `strategy` value does not confirm it either.
