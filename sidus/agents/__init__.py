"""Agents: oversee jobs that run on their own (cron), without spending tokens.

A job is tracked when its crontab line runs it through `sidus-run <name> -- <command>`. The wrapper records each
run (start, end, exit code, output) in <data>/agents.db, and the job can report what it did with events
(`sidus-run event "Created 3 drafts"`, or report.py from Python). Sidus only reads that database and the crontab
when the Agents page is open; nothing here runs a model.

run.py, db.py and report.py use only the standard library: cron starts them, and they must stay quick.
"""
