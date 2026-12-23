"""Signed approvals: what an agent plans, a person approves with an SSH key.

Maturity: **preview**.

:mod:`piceli.approval.request` is the document a person reads and signs, and
:mod:`piceli.approval.keys` checks the signature against a list of approvers.
``piceli mcp`` makes the requests and ``piceli approve`` signs them. See
``docs/mcp.md``.

Importing this package reads no file and contacts nothing.
"""
