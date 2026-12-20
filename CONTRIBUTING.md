# Contributing to Revora

For anyone changing this repository and opening pull requests, and above all
for coding agents (Claude Code, Codex, Cursor, Aider). `CLAUDE.md` is different:
it guides someone *using* Revora. This file is about contributing to it.

## No real contact data, anywhere it gets published

This repository is public. Revora's job is finding real people at real businesses,
so testing it turns up real names, addresses and phone numbers. Those stay on
your machine. A pull request once listed thirteen real people's work addresses,
with their names and employers, in its description and test fixtures, and
cleaning it up meant rewriting the branch.

**Never put any of these in a commit, test, fixture, comment, docstring, doc,
changelog entry, commit message, PR title, PR description, PR comment, review or
issue:**

- a real person's name, email address, phone number or street address;
- a real business found while testing: its name, domain, website URL or
  location, including inside HTML copied from its site;
- anything taken from `data/revora.db`, a user's export, an Outbox item, a reply,
  or a live test run.

**Do this instead:**

- Write fixtures by hand with fictional businesses and people. Use the reserved
  names wherever the code accepts them: `example.com`, `example.net`,
  `example.org`, and the `.example`, `.test` and `.invalid` top-level domains.
  `acme.com`-style placeholders are fine. Invented people get generic invented
  names.
- When a test needs markup that broke on a real site, rebuild the structure that
  broke (a `<br>` inside a span, a sentence shape, a schema.org block) with
  fictional content. Don't trim a copy of the real page.
- Report live checks as counts and types only: "found the decision maker on 17
  of 19 small-business sites (roofers, dentists, law firms)". Not a per-site
  table, not the addresses found, not the domains tried. Keep the detailed
  results in your local scratch directory.
- Vendors and infrastructure are fine to name, because they aren't contacts:
  Google, Cloudflare, Hunter, Instantly, DataForSEO, Greenhouse and so on.
  Companies named only for public product facts (whose job board format was
  tested) are fine too. Their staff are not.

**Before you push or open a PR**, check the diff and the description you're
about to post for addresses:

```bash
git diff origin/main | grep '^+' | grep -oE '[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[a-z]{2,}' | sort -u
```

Every hit should be a placeholder. If one isn't, fix it before pushing. Once
something is pushed to a public repository, deleting it later doesn't remove it:
old commits stay reachable by their hash and PR descriptions keep an edit
history.

## Test and verification email

Every test or verification email goes to an address you own, set up for that
purpose. Never to an address from a database, an export, a reply or a fixture.
Tests never send real email: use the fake providers in `tests/`.

## Releases (maintainers)

Use the repository release page for announcements:

```markdown
https://github.com/Aakarshk25/Revora/releases
```

Publish release announcements through the repository's release page.

## License, CLA and sign-off

Revora is licensed under the GNU Affero General Public License v3.0 only
(see `LICENSE`). Code from the MIT-licensed Harvey releases (0.3.x and
earlier) keeps its MIT notice in `NOTICE`.

### Contributor License Agreement

The inherited contributor agreement and its signing workflow are preserved
from the upstream project in `CLA.md` and `.github/workflows/cla.yml`; this
branding update does not change their terms or the rights holder they name.
Follow that agreement when contributing under its terms. Your contribution is still published under the AGPL for
everyone else.

To sign, post this comment on your pull request:

```text
I have read the Sellbird CLA and I agree to it.
```

A bot checks every pull request and records who signed. You only sign once,
and it covers your earlier contributions too.

### Sign-off

Also sign off every commit to certify that you wrote it or have the right to
submit it, under the
[Developer Certificate of Origin](https://developercertificate.org/):

```sh
git commit -s -m "Describe the change"
```

That adds a `Signed-off-by: Your Name <you@example.com>` line. Use the name and
email you commit with; a GitHub noreply address is fine.
