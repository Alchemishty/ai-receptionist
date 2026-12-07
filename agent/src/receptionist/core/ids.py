"""Typed identifiers. Construct only from validated values at boundaries."""

from typing import NewType

CallId = NewType("CallId", str)
ContactId = NewType("ContactId", str)
RuleId = NewType("RuleId", str)
NumberE164 = NewType("NumberE164", str)
OrgId = NewType("OrgId", str)
