# Security Policy

## Supported Versions

Security fixes are provided for the latest minor release line:

| Version | Supported          |
| ------- | ------------------ |
| 1.3.x   | :white_check_mark: |
| < 1.3   | :x:                |

## Reporting a Vulnerability

Please **do not** report security vulnerabilities through public GitHub issues.

Instead, report them privately using GitHub Private Vulnerability Reporting:

https://github.com/higamigu/flask-postgresql-audit/security/advisories/new

Please include as much of the following information as possible to help us
reproduce and assess the issue quickly:

- Affected `flask-postgresql-audit` version(s)
- PostgreSQL, SQLAlchemy, and database driver (`psycopg` / `psycopg2`) versions
- Steps to reproduce or a minimal proof of concept
- Potential impact and any suggested mitigation

We will acknowledge your report as soon as possible, coordinate a fix and
disclosure timeline with you, and credit you in the published advisory if you
wish.

## Database Object Upgrades

Because `flask-postgresql-audit` installs PostgreSQL functions and triggers into
your database, upgrading the Python package alone does not update SQL objects
that are already deployed. When a security release modifies SQL templates,
follow the release advisory to generate and apply an Alembic migration (or run
the documented SQL remediation) on existing databases.
