# Partner compute

Partner compute is GPU machines that a partner lets Patchwork use while they are idle. The plan is
[#133](https://github.com/patchworklabsorg/krater/issues/133).

**Name.** Outside Patchwork's private config, it is only ever "Partner compute". Never put a partner's name, host
names, addresses or site details in this repository, in issues, in the public gallery or in grant copy. They go in the
private sites file or in secrets.

## Sites and their codes

A site is one partner's set of machines. Krater knows a site only by its code: `PTN-` and four random digits, for
example `PTN-1234`.

- **Random, not sequential.** A sequential code would show how many partners Patchwork has.
- **Never reused.** A site that ends stays in the sites file with `"ended": true`, so its code is never given out
  again and its agent token stops working.
- **Where it shows.** Admins see the code on jobs, usage records, admin pages, log lines and reports. Members and the
  public see only "Partner compute".

To add a site, run:

```sh
uv run python -m krater.partner.sites new /path/to/partner-sites.json
```

It prints a new code, the entry to add to the file, and the site's agent token. The token is shown once. The file
keeps only its sha256. Give the token to the site's agents as a secret.

## The sites file

`KRATER_PARTNER_SITES_FILE` names a private JSON file. The portal reads it to check agent tokens, and the worker reads
it for the windows. Krater reads it again when it changes, so a new window or blackout needs no restart. If a change
does not parse, Krater keeps the last good file and logs an error.

```json
{
  "sites": [
    {
      "code": "PTN-1234",
      "token_sha256": "<sha256 of the agent token>",
      "timezone": "America/New_York",
      "windows": [{"days": ["mon", "tue", "wed", "thu", "fri"], "start": "22:00", "end": "07:00"}],
      "blackouts": [{"start": "2027-01-10T18:00:00-05:00", "end": "2027-01-10T23:00:00-05:00"}],
      "busy_source": "private_module:busy",
      "ended": false
    }
  ]
}
```

- **`windows`**: when the site's machines are free for Krater, in the site's own time zone. A window starts on each of
  its `days` at `start`, and ends at `end` on the same day, or on the next day when `end` is at or before `start`.
  Windows that touch are one span.
- **`blackouts`**: one-off times when the machines are not free, such as the partner's own scheduled use. Each needs
  a UTC offset.
- **`busy_source`** (optional): `module:function` of a private Python module on the path of both the worker and the
  portal (the portal reads it for the agent's `stop_by`), for example one that
  reads the partner's room booking system. Krater calls `function(code, start, end)` with UTC datetimes, and the
  function returns `(start, end)` pairs of busy times, with time zones. Krater subtracts them like blackouts and keeps
  each answer for 10 minutes. When the source fails, Krater uses its last answer, and tries again after 10 minutes.
  When it has no answer yet, Krater starts nothing at that site. Keep the module itself out of this repository.
