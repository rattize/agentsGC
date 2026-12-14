import { api } from "../api/client";
import { useResource } from "../api/polling";
import { EmptyState, ErrorBanner, LoadingBlock } from "../components/ErrorBanner";
import {
  AvailabilityBadge,
  HealthBadge,
  InstallationBadge,
  MetaBadge,
} from "../components/StatusBadge";
import { formatMib } from "../lib/format";

export function ModelsPage() {
  const models = useResource(
    (signal) => api.listModels({ limit: 100, signal }),
    [],
  );
  const backends = useResource(
    (signal) => api.listBackends({ limit: 100, signal }),
    [],
  );

  return (
    <section aria-labelledby="models-heading">
      <h1 id="models-heading">Models &amp; Backends</h1>
      <p className="lead">
        This screen reports model versions, installation, availability, mock
        status, estimated resources and backend health. Models and backends are
        registered in the server configuration file; the GUI does not install,
        register or modify them.
      </p>

      <section aria-labelledby="model-list-heading">
        <h2 id="model-list-heading">Models</h2>
        <ErrorBanner error={models.error} title="Models could not be loaded" />
        {models.loading ? <LoadingBlock label="Loading models…" /> : null}
        {models.data && models.data.items.length === 0 ? (
          <EmptyState>No models are registered in this configuration.</EmptyState>
        ) : null}
        {models.data && models.data.items.length > 0 ? (
          <div className="table-scroll">
            <table>
              <caption>
                Registered model versions ({models.data.items.length})
              </caption>
              <thead>
                <tr>
                  <th scope="col">Model</th>
                  <th scope="col">Version</th>
                  <th scope="col">Modality</th>
                  <th scope="col">Backend</th>
                  <th scope="col">Installation</th>
                  <th scope="col">Availability</th>
                  <th scope="col">Mock</th>
                  <th scope="col">Lane</th>
                  <th scope="col">Peak VRAM</th>
                  <th scope="col">Timeout</th>
                  <th scope="col">Output formats</th>
                  <th scope="col">License</th>
                </tr>
              </thead>
              <tbody>
                {models.data.items.map((model) => (
                  <tr key={`${model.id}@${model.version}`}>
                    <th scope="row">
                      <strong>{model.name}</strong>
                      <br />
                      <code>{model.id}</code>
                    </th>
                    <td>{model.version}</td>
                    <td>
                      <MetaBadge value={model.modality} />
                    </td>
                    <td>
                      <code>{model.backend_id}</code>
                    </td>
                    <td>
                      <InstallationBadge value={model.installation} />
                    </td>
                    <td>
                      <AvailabilityBadge value={model.availability} />
                    </td>
                    <td>{model.mock ? "yes (deterministic mock)" : "no"}</td>
                    <td>{model.resources.lane}</td>
                    <td>
                      {model.resources.lane === "gpu"
                        ? formatMib(model.resources.peak_vram_mib)
                        : "not applicable"}
                    </td>
                    <td>{model.resources.timeout_seconds} s</td>
                    <td>{model.output_formats.join(", ") || "unknown"}</td>
                    <td>
                      {model.license_url ? (
                        <a
                          href={model.license_url}
                          target="_blank"
                          rel="noreferrer noopener"
                        >
                          License
                        </a>
                      ) : (
                        <span className="meta">none recorded</span>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : null}
      </section>

      <section aria-labelledby="backend-list-heading">
        <h2 id="backend-list-heading">Backends</h2>
        <ErrorBanner error={backends.error} title="Backends could not be loaded" />
        {backends.loading ? <LoadingBlock label="Loading backends…" /> : null}
        {backends.data && backends.data.items.length === 0 ? (
          <EmptyState>No backends are registered.</EmptyState>
        ) : null}
        {backends.data && backends.data.items.length > 0 ? (
          <div className="table-scroll">
            <table>
              <caption>Backend diagnostics</caption>
              <thead>
                <tr>
                  <th scope="col">Backend</th>
                  <th scope="col">Type</th>
                  <th scope="col">Health</th>
                  <th scope="col">Enabled</th>
                </tr>
              </thead>
              <tbody>
                {backends.data.items.map((backend) => (
                  <tr key={backend.id}>
                    <th scope="row">
                      <code>{backend.id}</code>
                    </th>
                    <td>{backend.type}</td>
                    <td>
                      <HealthBadge value={backend.health} />
                    </td>
                    <td>{backend.enabled ? "enabled" : "disabled"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : null}
      </section>

      <section aria-labelledby="operator-guidance-heading">
        <h2 id="operator-guidance-heading">Operator guidance</h2>
        <ul>
          <li>
            Register models and backends in the server configuration file; the
            GUI is read-only for the catalogue.
          </li>
          <li>
            A model is usable only when its availability is <code>ready</code>.
            Missing weights or an unhealthy backend keep submission disabled.
          </li>
          <li>
            Mock models are deterministic and do not use CUDA, weights or the
            network, which makes them suitable for UI and pipeline checks.
          </li>
        </ul>
      </section>
    </section>
  );
}
