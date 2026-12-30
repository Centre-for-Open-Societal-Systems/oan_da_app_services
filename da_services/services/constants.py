"""Names the rest of the app agrees on.

Role names follow the five actors in FSD 2.2 / HLD 3. A "Woreda Officer" or "Senior DA"
is not a role: HLD 3 and 10.1 are explicit that they gain approval authority only by
being granted the Supervisor role through RBAC, so the title never appears here.
"""

# Roles (FSD Appendix B, HLD 3). Desk access is granted to officer-type roles only; the
# DA reaches the system through the mobile app and the v1 API.
ROLE_DA = "Development Agent"
ROLE_SUPERVISOR = "Supervisor"
ROLE_EXECUTIVE = "Executive"
ROLE_ADMIN = "OAN Administrator"
ROLE_COMMS = "Communications Officer"
# Read on DA Visit Chart and nothing else: the service accounts of the central dashboards and reports.
ROLE_DASHBOARD_VIEWER = "DA Dashboard Viewer"

# The sender name on every request DA Services makes to a staff API (the OpenG2P envelope's
# sender_app_mnemonic). The same on every site.
SENDER_APP = "da-services"

# DA Kebele row created on migrate (setup/install.py) for "no Kebele"; it keeps this spelling.
NOT_ASSIGNED_KEBELE = "Not Assigned"


# Registry-owned vocabulary mirrored here so code does not scatter string literals.
# Active Status (FSD 3.2.1 column 5) is set by Part 2 lifecycle outcomes.
ACTIVE_STATUS_ACTIVE = "Active"
ACTIVE_STATUS_ON_LEAVE = "On-leave"
ACTIVE_STATUS_SEPARATED = "Separated"
ACTIVE_STATUSES = (ACTIVE_STATUS_ACTIVE, ACTIVE_STATUS_ON_LEAVE, ACTIVE_STATUS_SEPARATED)

# Approval Status (FSD 3.2.1 column 9).
APPROVAL_STATUSES = ("Draft", "Awaiting review", "Approved", "Published")
