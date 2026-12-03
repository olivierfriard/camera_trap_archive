# Automatic sighting codes

New photo/video sightings use `A` + `YYMMDD` + the current user's code + camera
initials + a two-digit daily serial, for example `A261202UNIMR01`. The initials
come from the selected camera's trimmed `nome` and `cognome`, uppercased, even
when the editable **Operatore** name differs. Missing name components contribute
no initial. Existing sighting codes are not rewritten.

The form requests a suggestion when its date or camera changes, including dates
detected by OCR/EXIF, manual dates and the photo date-choice buttons. The endpoint
`/next_sighting_code` under the application root requires authentication and an
owned camera. Browser requests use the Jinja-generated URL, including deployment
prefixes. Stale responses cannot overwrite a more recent date/camera selection or
a manually edited code.

All camera initials share the series for the exact base `A` + `YYMMDD` + user code.
The query reads `sighting.code` using that literal prefix. The next serial is one
more than the greater of the number of matching rows and their highest recognized
two-digit serial. This counts legacy unnumbered/numbered sightings and avoids
filling gaps below existing serials. For example, an existing `A250909UNI` makes
the next code for Mario Rossi `A250909UNIMR02`. No suggestions reserve a number.
After `99`, automatic generation reports exhaustion; a custom code remains possible.

For automatic codes, the backend recalculates the serial in the sighting insert
transaction. A PostgreSQL advisory transaction lock derived from the base prevents
two automatic saves in the same series from allocating concurrently. Video saves
hold it through the sighting insert/commit; photo saves hold it through the atomic
sighting/media/archive-job transaction. A final code can therefore differ from an
earlier suggestion when another sighting has been saved in the meantime.

Editing the code input marks it as custom. Custom codes retain the existing
duplicate check and survive validation errors; changing date/camera requests a new
automatic code again. Existing sighting edit pages do not load this script and keep
their codes until explicitly edited. No new columns or indexes are required; the
current small table is read by prefix and its only existing index is the ID primary
key. Restart Flask and deploy the updated static JavaScript/templates together.
