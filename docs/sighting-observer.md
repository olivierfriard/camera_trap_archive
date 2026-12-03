# Sighting observer

Run the additive, idempotent migration before deploying/restarting Flask:

```bash
.venv/bin/python scripts/migrate_sighting_observer.py
```

`sighting.observer_name TEXT` stores the editable **Operatore** name independently
from `sighting.operator`, which remains the authenticated account owner used for
permissions, camera selection, archive jobs and admin filters. Existing sightings
are left unchanged, with a null observer name. No new index is required because
observer names are displayed but not used for filtering or sorting.

On new photo/video sightings, selecting a camera loads its `nome` and `cognome`
through the existing scoped camera-details route and fills **Operatore**. Names
are trimmed and joined by one space; absent names leave an empty editable field.
Only a response matching the currently selected camera may update it. Loading a
form or redisplaying a validation error preserves the user's entered name. Another
camera selection applies that camera's default again. Without JavaScript, the
operator remains manually editable.

The form keeps its existing `operator` POST key, but the backend stores that value
only in `observer_name`. The signed-in account remains authoritative for ownership.
Owners and admins can also edit the observer name later, without automatic camera
name replacement on existing sightings. For legacy sightings with no saved name,
the edit form initially shows the owner's full name; no data is backfilled until
the form is saved. Lists and detail pages show **Non indicato** for a missing
observer, and escape all user-entered names.
