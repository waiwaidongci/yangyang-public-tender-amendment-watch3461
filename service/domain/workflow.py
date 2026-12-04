"""Register public tender amendment watch business actions."""
from . import notice_rules, bulletins, publisher_access, amendment_recall, dispatch_log
from . import batch_dispatch


def configure(db):
    notice_rules.configure(db)
    bulletins.configure(db)
    publisher_access.configure(db)
    dispatch_log.configure(db)
    batch_dispatch.configure(db)


ACTIONS = {
    "stage-notice-rules": notice_rules.stage,
    "activate-notice-rules": notice_rules.activate,
    "read-notice-rules": notice_rules.read,
    "notice-timeline": notice_rules.timeline,
    "notice-rule-diff": notice_rules.differing_keys,
    "ingest-amendment": bulletins.ingest,
    "get-amendment": bulletins.read,
    "amendment-revisions": bulletins.history,
    "amendment-quarantine": bulletins.exclusions,
    "authorize-publisher": publisher_access.publish,
    "publisher-access": publisher_access.read,
    "publisher-history": publisher_access.history,
    "publisher-coverage": publisher_access.inspect,
    "find-amendments": amendment_recall.search,
    "explain-amendment": amendment_recall.explain,
    "compare-notice-days": amendment_recall.compare,
    "dispatch-amendment": dispatch_log.issue,
    "dispatch-status": dispatch_log.status,
    "revoke-dispatch": dispatch_log.cancel,
    "dispatch-history": dispatch_log.history,
    "dispatch-batch": batch_dispatch.issue,
    "plan-dispatch-batch": batch_dispatch.plan,
    "dispatch-batch-status": batch_dispatch.status,
    "audit-publisher-audience": publisher_access.audience_check,
}
REPLAY_ACTIONS = ('stage-notice-rules', 'activate-notice-rules', 'ingest-amendment',
                  'authorize-publisher', 'dispatch-batch')
