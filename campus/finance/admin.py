"""Finance has no pages in the Django admin site (lock L42, owner decision D14).

Only the system admin opens the admin site, and docs/02 §3 gives the system admin no access
to fee structures, fee plans, payments, matching, statement imports or refunds. Finance staff
work through the API (docs/03 §5.2, row "Finance"). So no finance model is registered here.
"""
