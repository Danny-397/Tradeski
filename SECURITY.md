# Security policy

## Reporting a problem

Please don't describe a security problem in a public issue. Use the
[private report form](https://github.com/Danny-397/Tradeski/security/advisories/new) instead. Only
the maintainer can see what you send.

If GitHub doesn't show you that form, [open an issue](https://github.com/Danny-397/Tradeski/issues/new)
that only asks for a private way to get in touch, and leave out the details.

Please include what the problem is, how to reproduce it, which part is affected (website, API or sign-in), and what someone
could do with it.

Tradeski is run by one person, so a reply can take a few days. Please allow time for a fix
before you publish anything. You'll be credited if you'd like to be.

## What's covered

The code in this repository, [tradeski.dev](https://www.tradeski.dev) and its API. The reports
that matter most are ways to:

- sign in as someone else, or keep using an account after it has signed out
- read or change another person's alerts, holdings or saved screens
- misuse password reset
- get at API keys or other secrets
- run code in someone else's browser

Fixes go into the latest version on `main`. Older versions don't get separate fixes.

## What isn't

- Wrong, late or missing market data. That's a bug, so please open a normal issue.
- Problems in Render, Vercel or the data providers themselves. Please tell them.

## Testing safely

Use your own account when you test. Please don't open other people's data, and don't flood the
site with requests, because it runs on a small server.
