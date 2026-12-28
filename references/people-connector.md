# The people connector

`scripts/weave_connector.py` gives Weave's people to any agent as JSON, from a shell or through Chronicle's connector interface (version 1). It opens the database read-only.

## A card

One record per person or company. Its lines come in this order:

1. who they are to the user, and whether they have died
2. other names and pronouns
3. family, then who they know. People met in the same way share a line.
4. email, phone, address, city
5. work
6. birthday (with the month in words), other dates, pets, diet, notes
7. all other facts, the surest first, then preferences
8. links, and after them the links below a confidence of 0.8, as `unconfirmed links, may be someone else's`

Emails, phones, addresses, jobs, dates and pets also come from the address book tables (`book_emails`, `book_phones`, `book_addresses`, `book_orgs`, `book_significant_dates`, `book_pets`) where the database has them. Something said twice is shown once. Superseded and expired facts, and pseudo entries, are left out.

## Options

| Option | What it does |
|---|---|
| `db` | the path of `weave.sqlite`; default `WEAVE_DB`, else Weave's place under `HERMES_HOME` |
| `archived` | `true` to include archived people |
| `skip` | people or companies to leave out, by name or id |
| `skip_tags` | leave out everyone with one of these tags |
| `leave_out_facts` | kinds of facts to leave out; `*` stands for anything |

The connector refuses an option that isn't in this table, so a misspelt `skip` can't let someone in.

**Skipping.** A skipped person is in no answer of any method. A line about somebody else goes too when it has the skipped person's full name. A skipped company loses its card, but people still work there. The connector doesn't recognize a nickname or a changed spelling in free text.

**Facts.** By default the connector leaves out what Weave and its lookup tools note about their own work: scores, enrichment states and dates, ids of other systems, `username` (it is the end of one of the links) and `account_on` (it only says that some site knows the mail address). Your own list replaces that one, which is `LEAVE_OUT` in the script. `[]` shows everything. `"unconfirmed links"` in the list drops the guessed links and keeps the others; `"profile_*"` drops both.
