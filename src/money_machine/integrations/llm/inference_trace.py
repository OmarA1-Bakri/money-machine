"""Local MLflow tracing for one A05 call. Never export prompts or raw responses."""

from __future__ import annotations

import importlib
import os
import re
from dataclasses import dataclass
from typing import Any

from money_machine.agents.contracts.product_strategy import ProductDraft
from money_machine.application.inference_authorization import digest
from money_machine.integrations.llm.interface import LLMCallMetadata


def _safe_text(value: str) -> str:
    # Allow short plain product labels only. Suppress URLs, contact details,
    # provider identifiers, long opaque strings and credential-shaped values.
    if not re.fullmatch(r"[a-zA-Z][a-zA-Z &,'-]{0,99}", value) or re.search(
        r"(?i)secret|password|token|bearer|api.?key|credential|sk-|https?|[a-z]{24}", value
    ):
        return "[redacted]"
    return value


@dataclass(frozen=True)
class InferenceTrace:
    """Use the process's preconfigured local SQLite experiment, synchronously."""

    experiment_id: str

    def client(self) -> Any:
        if (
            os.getenv("MLFLOW_DISABLE_TELEMETRY") != "true"
            or os.getenv("MLFLOW_ENABLE_OTLP_EXPORTER", "false") != "false"
            or os.getenv("MLFLOW_ENABLE_ASYNC_TRACE_LOGGING", "false") != "false"
        ):
            raise ValueError("private synchronous MLflow required")
        mlflow = importlib.import_module("mlflow")
        uri = mlflow.get_tracking_uri()
        if not uri.startswith("sqlite:////"):
            raise ValueError("local MLflow tracking required")
        client = mlflow.MlflowClient(tracking_uri=uri)
        if not client.get_experiment(self.experiment_id).artifact_location.startswith("file:///"):
            raise ValueError("local MLflow artifacts required")
        return client

    def start(self, bindings: dict[str, str]) -> str:
        span = self.client().start_trace(
            "A05 product strategy",
            span_type="LLM",
            experiment_id=self.experiment_id,
            inputs=bindings,
            tags=bindings,
        )
        return str(span.trace_id)

    @staticmethod
    def _outputs(draft: ProductDraft, usage: LLMCallMetadata) -> dict[str, object]:
        return {
            "title": _safe_text(draft.title),
            "flagship_feature": _safe_text(draft.flagship_feature),
            "hubs": [
                {"name": _safe_text(hub.name), "page_count": hub.page_count} for hub in draft.hubs
            ],
            "output_sha256": digest(draft.model_dump(mode="json")),
            "usage": usage.model_dump(mode="json", exclude_none=True),
        }

    def finish(self, trace_id: str, draft: ProductDraft, usage: LLMCallMetadata) -> None:
        client = self.client()
        outputs = self._outputs(draft, usage)
        client.end_trace(trace_id, outputs=outputs)
        (span,) = client.get_trace(trace_id, display=False).data.spans
        if span.outputs != outputs:
            raise RuntimeError("trace readback failed")

    def recover(
        self, bindings: dict[str, str], draft: ProductDraft, usage: LLMCallMetadata
    ) -> None:
        """Reuse an exported span, or close a new local span after process loss."""
        client = self.client()
        records = client.search_traces(
            locations=[self.experiment_id],
            filter_string=f"tags.agent_run_id = '{bindings['agent_run_id']}'",
            max_results=2,
        )
        if not records:
            self.finish(self.start(bindings), draft, usage)
            return
        (record,) = records
        (span,) = client.get_trace(record.info.trace_id, display=False).data.spans
        if span.inputs != bindings or span.outputs != self._outputs(draft, usage):
            raise RuntimeError("A05 trace mismatch")

    def failed(self, trace_id: str) -> None:
        self.client().end_trace(trace_id, outputs={"effect_state": "UNKNOWN"}, status="ERROR")
