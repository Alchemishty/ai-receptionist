"use client";
// Developer › System: what health reports, and whether this tab gets live updates.
import { getHealth } from "@/api/onboarding";
import { useLiveResource } from "@/app/owner/useLiveResource";
import { formatIst } from "@/lib/time";

const HEALTH_TABLES = ["owner_profile"] as const;

export default function SystemPage() {
  const { resource, live } = useLiveResource(getHealth, HEALTH_TABLES);
  return (
    <div className="panel">
      <h1 className="section-title">System</h1>
      {resource.status === "loading" && <p className="muted">Checking…</p>}
      {resource.status === "failed" && <p role="alert" className="error">API unreachable: {resource.message}</p>}
      {resource.status === "loaded" && (
        <dl className="facts">
          <div>
            <dt>API</dt>
            <dd>{resource.value.status}</dd>
          </div>
          <div>
            <dt>Owner profile</dt>
            <dd>{resource.value.owner_profile ? "saved" : "missing"}</dd>
          </div>
          <div>
            <dt>Setup</dt>
            <dd>{resource.value.setup_complete ? "complete" : "not finished"}</dd>
          </div>
          <div>
            <dt>Voice worker</dt>
            <dd>
              {resource.value.voice_worker.is_alive ? "alive" : "offline"}
              {resource.value.voice_worker.last_seen_at && `, last seen ${formatIst(resource.value.voice_worker.last_seen_at)}`}
            </dd>
          </div>
          <div>
            <dt>Live updates</dt>
            <dd>{live}</dd>
          </div>
        </dl>
      )}
    </div>
  );
}
