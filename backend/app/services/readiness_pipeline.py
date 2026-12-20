"""Recoverable shared-job pipeline for deterministic readiness generation."""

from collections.abc import Iterable
from contextlib import closing

from ..adapters.readiness.audit import AuditReadinessProducer
from ..adapters.readiness.restaurant import RestaurantReadinessProducer
from ..adapters.readiness.ticket import TicketReadinessProducer
from ..repositories.readiness_repository import ReadinessRepository
from ..services.readiness_policy import ReadinessPolicy


class ReadinessPipeline:
    def __init__(self, repository: ReadinessRepository, *, producers: Iterable | None = None, lead_days: int = 7, max_actions: int = 100, timezone_name: str = "Asia/Shanghai"):
        self.repository = repository
        self.producers = list(producers or [AuditReadinessProducer(), RestaurantReadinessProducer(), TicketReadinessProducer()])
        self.lead_days = lead_days
        self.max_actions = max_actions
        self.timezone_name = timezone_name

    async def process(self, job) -> None:
        run_id = getattr(job, "target_id", None)
        lease_guard = (
            getattr(job, "id", None),
            getattr(job, "lease_owner", None),
            getattr(job, "attempt_count", None),
        )
        if not run_id or not lease_guard[0] or not lease_guard[1] or not isinstance(lease_guard[2], int):
            return
        run = self.repository.get_run(run_id)
        if not run:
            raise RuntimeError("readiness_run_not_found")
        if run.get("cancel_requested") or not self.repository.mark_running(run_id, lease_guard=lease_guard):
            return
        proposals, issues = [], []
        with closing(self.repository.database.connect()) as connection:
            for producer in self.producers:
                current = self.repository.get_run(run_id)
                if not current or current.get("cancel_requested"):
                    return
                try:
                    # Producers only read local SQLite facts in this slice.  Keep the
                    # connection on its owning thread; no external I/O is performed.
                    generated, producer_issues = producer.produce(connection, run, lead_days=self.lead_days, timezone_name=self.timezone_name)
                    proposals.extend(generated)
                    issues.extend({"producer": getattr(producer, "name", producer.__class__.__name__), **item} for item in producer_issues)
                except Exception as exc:
                    issues.append({"producer": getattr(producer, "name", producer.__class__.__name__), "code": "producer_failed", "details": {"type": type(exc).__name__}})
        actions, rejected = ReadinessPolicy.dedupe_sort(proposals, trip_version_id=run["trip_version_id"], max_actions=self.max_actions)
        result_issues = [
            {
                "producer": issue.get("producer", "unknown"),
                "code": issue.get("code", "producer_issue"),
                "details": issue.get("details", issue),
                "target_pointer": issue.get("target_pointer"),
            }
            for issue in issues
        ]
        for rejection in rejected:
            result_issues.append({"producer": "policy", "code": rejection["reason"], "details": rejection})
        failed = bool(result_issues and not actions)
        status = "failed" if failed else ("partial" if result_issues else "ready")
        self.repository.publish_result(
            run_id,
            lease_guard=lease_guard,
            status=status,
            actions=actions,
            issues=result_issues,
            summary={
                "actions": len(actions),
                "issues": len(result_issues),
                "blocking": sum(item["severity"] == "blocking" for item in actions),
                "important": sum(item["severity"] == "important" for item in actions),
            },
        )
