## TRRF

### About

The Trial Ready Registry Framework (or TRRF) has been forked from the Rare Disease Registry Framework (or RDRF) by Queensland University of Technology's eResearch team in order to produce a trial ready framework that is fit for purpose across all diseases, with easy deployment, availability and efficient use.

RDRF has been developed at the [Centre for Comparative Genomics](http://ccg.murdoch.edu.au), Murdoch University, Western Australia.

The Rare Disease Registry Framework (RDRF) is an open source tool for the creation of web-based patient registries. What makes it unique is that data entry forms are based on reusable data element definitions (called "Common Data Elements" ) which can be created and/or loaded into the system at runtime. This means that registries can be created and modified without changes to the source code.

### Contact

Hosted on GitHub:

https://github.com/eresearchqut/trrf

Email:

[matthew.bellgard@qut.edu.au](mailto:matthew.bellgard@qut.edu.au)

### Debugging in the dev container

Rebuild and reopen the workspace in the dev container after changing its
configuration. The dev container is part of the TRRF Compose project, starts
the `db` and `clinicaldb` services, and shares the Compose network with Django.

Open **Run and Debug** in VS Code and start **Django: Compose (debugpy)**. The
launch task rebuilds and starts the `runserver` service with the debug override,
waits for port 5678, and attaches to the Django process. Source paths under
`/app` in the service are mapped to the local `trrf` directory. The debugger
connects to the `runserver` service by Compose DNS rather than a host bridge.

The debug configuration runs Django's built-in `runserver` with `--noreload` so
the debugger stays attached to one process. Stop the service with the **Django:
Stop debug server** task when debugging is complete; the databases and dev
container remain running.

### Completed one-off modules

The parent dashboard offers **Contact curator for changes** and a neutral-grey
**View** button with a read-only lock indicator for completed one-off modules.
The contact link uses the configured `CURATOR_EMAIL`. View opens the existing
read-only form route for that participant and context; that route rejects POST
and DELETE requests. This dashboard action does not change edit permissions on
other routes. Incomplete one-off and longitudinal module actions are unchanged.

### RxNorm lookup

The medication lookup includes current and obsolete (`SUPPRESS=O`) RxNorm names.
The lookup presents medication names without technical identifiers or obsolete
labels; suppression status is retained with the saved selection. Users can
choose the name they entered from the suggestions instead of selecting a
catalogue match. Editor-suppressed and non-prescribable names remain excluded.
Historical ingredient relationships are not inferred if they are absent from
the imported active relationships.

After applying migrations, an existing catalogue must be rebuilt to include
obsolete names: run `python3 rdrf/manage.py import_rxnorm --full-rebuild` from
the RDRF root. A rebuild activates the new snapshot and prunes the superseded
catalogue; obtain approval before running it against a shared database.

#### RxNorm import recovery

The admin import runs as a best-effort subprocess in the web container, not a
durable queue. Container termination or a Python/Django startup error can leave
an import pending or running. Its output and errors go to the container logs;
the admin history flags records older than one hour for checking, not as proof
that they have stopped. Large imports can legitimately take longer.

Before recovery, prevent new admin imports and check the container logs and
processes on **every** replica, including for processes still starting. Do not
reconcile a record merely because it is old. On PostgreSQL the import uses an
advisory lock; recovery refuses to proceed while that lock is held,
but the lock alone cannot detect a process that has not acquired it yet.
Keep new launches paused until recovery is complete.
An attempt that encounters the lock remains pending so it cannot accidentally
fail a record being claimed by another process; check the logs before recovery.

In the RxNorm imports admin history, a superuser can select **Mark abandoned**
on a pending or running record, review the warning and confirm the checks.
This marks that record failed; it does not stop or restart a process. After
recovery, use **Download and import current RxNorm release** to start a new
attempt. The confirmation does not pause other users' imports: keep launches
paused operationally until recovery is complete.

As an operator alternative, from the RDRF root, under the same settings,
database and environment as the web application, a verified pending record
may be resumed with:

```sh
python3 rdrf/manage.py import_rxnorm --import-id ID
```

Alternatively, after confirming no import process is active or starting, mark
an abandoned pending or running record failed and launch a fresh import:

```sh
python3 rdrf/manage.py reconcile_rxnorm_import --import-id ID --confirm-no-processes
python3 rdrf/manage.py import_rxnorm
```

The import command also marks previous running records failed after acquiring
the PostgreSQL advisory lock. Check the history and logs after either recovery;
these commands change the shared catalogue and import history.

### Report previews

The reports list includes a **Preview** button alongside CSV and JSON downloads.
It opens a read-only table of up to the first 100 matching participant records,
ordered by participant ID, using the CSV export's headings and column order.
The same report access permissions, registry restrictions, working-group and
consent filters apply. CSV heading validation also applies to previews.
Downloads from either page continue to include all matching records.

In the report designer, **Exclude patients by working group** removes patients
belonging to any selected exclusion group before inclusion and consent filters
are applied. Exclusion takes precedence: a patient in both a test group and an
included default group will not appear in previews, CSV or JSON downloads.
Leave the exclusion filter disabled to preserve existing report behaviour.
Registry definition exports retain these selections in the optional
`exclude_working_groups` report key; older definitions without it have no
working-group exclusions.

### Restoring QA data

Replace both local databases from plain SQL PostgreSQL dumps with:

```shell
scripts/restore-qa-dumps.sh /path/to/primary.sql /path/to/clinical.sql
```

The script starts both database containers, stops Django, drops and recreates
the local `webapp` databases, normalizes Azure PostgreSQL ownership and ACL
metadata, restores each dump transactionally, and validates table ownership and
counts. Existing local database contents are destroyed.

### Publications

**Please cite the following**:

Bellgard MI, Snelling T, McGree JM. RD-RAP: beyond rare disease patient registries, devising a comprehensive data and analytic framework. Orphanet J Rare Dis. 2019;14(1):176. Published 2019 Jul 12. doi:10.1186/s13023-019-1139-9

**Other relevant publications**:

Matthew I Bellgard, Lee Render, Maciej Radochonski and Adam Hunter, Second generation registry framework, Source Code Biol Med. 2014 Jun 20;9:14.

Matthew Bellgard, Christophe Beroud, Kay Parkinson, Tess Harris, Segolene Ayme, Gareth Baynam, Tarun Weeramanthri, Hugh Dawkins and Adam Hunter, Dispelling myths about rare disease registry system development. Source Code for Biology and Medicine, 2013. 8(1): p. 21.

Rodrigues M, Hammond-Tooke G, Kidd A, Love D, Patel R, Dawkins H, Bellgard M, Roxburgh R, The New Zealand Neuromuscular Disease Registry. J Clin Neurosci, 2012. 19(12): p. 1749-50.

Bellgard MI, Macgregor A, Janon F, Harvey A, O'leary P, Hunter A and Dawkins H, A modular approach to disease registry design: successful adoption of an internet-based rare disease registry. Hum Mutat 33: E2356-2366.
