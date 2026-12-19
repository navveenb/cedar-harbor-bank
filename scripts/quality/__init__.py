"""V8 (Parts 9 and 32): the build gates' own checkers, small enough to read.

Real pipelines use mature tools (jscpd or PMD CPD for duplication, radon or
lizard for complexity, gitleaks or trufflehog for secrets, squawk for
migrations, k6 or Locust for load). These are standard-library versions that
show what each gate measures. scripts/gates.py runs them in order.
"""
