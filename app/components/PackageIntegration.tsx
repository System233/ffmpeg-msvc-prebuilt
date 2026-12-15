import { useEffect, useState, type ReactNode } from "react";
import { Link } from "react-router";
import { Cog, Download } from "lucide-react";
import { Tabs } from "@base-ui/react/tabs";
import type { Entry, Variant } from "../domain/catalog";
import {
  supportsIntegration,
  cmakeIntegration,
  mesonIntegration,
  vcpkgIntegration,
  type RegistryIndex,
  type IntegrationFile,
} from "../domain/integration";
import { linkageLabel, t, type Language } from "../i18n";
import { localized } from "../i18n/routing";
import { CopyButton } from "./ui";
import { HighlightedCode } from "./HighlightedCode";

export type IntegrationSelection = {
  mode: string;
  debug: boolean;
};

type Props = {
  entry: Entry;
  variant: Variant;
  arch: string;
  license: string;
  children?: ReactNode;
  directDownload?: ReactNode;
  linkage?: string;
  lang: Language;
  repository: string;
  previewRegistry?: RegistryIndex;
  selection: IntegrationSelection;
  onChange: (update: Partial<IntegrationSelection>) => void;
};

function Snippet({
  file,
  lang,
  debugOption,
}: {
  file: IntegrationFile;
  lang: Language;
  debugOption?: ReactNode;
}) {
  return (
    <section className="integration-file">
      <div className="section-head">
        <div className="integration-file-title">
          <strong>{file.name}</strong>
          {file.supportsDebug && debugOption}
        </div>
        <CopyButton
          value={file.code}
          label={t(lang, "doc.copyCode") + " " + file.name}
          lang={lang}
        />
      </div>
      <pre tabIndex={0} aria-label={file.name}>
        <HighlightedCode code={file.code} language={file.language} />
      </pre>
    </section>
  );
}

export function PackageIntegration({
  entry,
  variant,
  arch,
  license,
  children,
  directDownload,
  linkage = "shared",
  lang,
  repository,
  previewRegistry,
  selection: { mode, debug },
  onChange,
}: Props) {
  const [registry, setRegistry] = useState<RegistryIndex | null | undefined>(
    previewRegistry,
  );
  const combined = directDownload !== undefined;
  const supported = supportsIntegration(variant, linkage, license);
  const selected =
    combined &&
    (!supported || (mode === "vcpkg" && entry.channel !== "release"))
      ? "download"
      : mode === "vcpkg" && entry.channel !== "release"
        ? "cmake"
        : mode;
  const withDebug = debug && !!variant.debug;

  useEffect(() => {
    if (selected !== "vcpkg" || registry !== undefined) return;
    const controller = new AbortController();
    const url =
      repository.replace(
        "https://github.com/",
        "https://raw.githubusercontent.com/",
      ) + "/vcpkg-registry/releases.json";
    fetch(url, { signal: controller.signal })
      .then((response) => {
        if (!response.ok) throw new Error("Registry unavailable");
        return response.json() as Promise<RegistryIndex>;
      })
      .then((index) => {
        if (!controller.signal.aborted) setRegistry(index);
      })
      .catch(() => {
        if (!controller.signal.aborted) setRegistry(null);
      });
    return () => controller.abort();
  }, [selected, registry, repository]);

  const files =
    selected === "cmake"
      ? cmakeIntegration(variant, withDebug)
      : selected === "meson"
        ? mesonIntegration(variant, withDebug)
        : selected === "vcpkg" && registry
          ? vcpkgIntegration(entry, license, withDebug, registry, repository)
          : [];

  const methods = [
    { value: "cmake", label: "CMake", icon: "cmake.png" },
    {
      value: "vcpkg",
      label: "vcpkg",
      icon: "vcpkg.png",
      disabled: entry.channel !== "release",
    },
    { value: "meson", label: "Meson" },
  ];
  const methodLabel = (method: {
    value: string;
    label: string;
    icon?: string;
  }) => (
    <>
      {method.icon ? (
        <img
          src={import.meta.env.BASE_URL + "icons/" + method.icon}
          alt=""
          width={18}
          height={18}
        />
      ) : method.value === "download" ? (
        <Download size={18} aria-hidden="true" />
      ) : (
        <Cog size={18} aria-hidden="true" />
      )}
      {method.label}
    </>
  );
  const context = (
    <p className="muted integration-context">
      FFmpeg {entry.upstream} · {entry.date} ·{" "}
      {selected !== "vcpkg" && arch.toUpperCase() + " · "}
      {linkageLabel(lang, "shared", true)} · {license.toUpperCase()}
    </p>
  );
  const guide = (
    <Link className="subtle-link" to={localized(lang, "/integration/")}>
      {t(lang, "integration.documentation")}
    </Link>
  );
  const debugOption = variant.debug && (
    <label className="integration-debug">
      <input
        type="checkbox"
        checked={withDebug}
        onChange={(e) => onChange({ debug: e.target.checked })}
      />
      {t(lang, "integration.debug")}
    </label>
  );
  const instructions = (
    <>
      {files.length > 0 && (
        <p className="integration-help">
          {t(
            lang,
            selected === "cmake"
              ? "integration.cmakeHelp"
              : selected === "meson"
                ? "integration.mesonHelp"
                : "integration.vcpkgHelp",
          )
            .split("`")
            .map((part, index) =>
              index % 2 === 1 ? <code key={index}>{part}</code> : part,
            )}
        </p>
      )}
      {selected === "vcpkg" && files.length === 0 && (
        <p role="status" className="muted">
          {t(
            lang,
            registry === undefined
              ? "integration.registryLoading"
              : "integration.registryUnavailable",
          )}
        </p>
      )}
      {files.map((file) => (
        <Snippet
          key={file.name}
          file={file}
          lang={lang}
          debugOption={debugOption}
        />
      ))}
      {selected === "vcpkg" && previewRegistry && (
        <p className="muted">{t(lang, "integration.registryPreview")}</p>
      )}
    </>
  );

  if (combined) {
    const tabs: {
      value: string;
      label: string;
      icon?: string;
      disabled?: boolean;
    }[] = [
      { value: "download", label: t(lang, "integration.directDownload") },
      ...(supported ? methods : []),
    ];
    return (
      <section
        className="package-integration is-combined"
        aria-label={t(lang, "integration.acquisitionMethod")}
      >
        <Tabs.Root
          value={selected}
          onValueChange={(value) => onChange({ mode: String(value) })}
        >
          <Tabs.List
            className="integration-methods"
            aria-label={t(lang, "integration.acquisitionMethod")}
          >
            {tabs.map((method) => (
              <Tabs.Tab
                key={method.value}
                value={method.value}
                disabled={method.disabled}
              >
                {methodLabel(method)}
              </Tabs.Tab>
            ))}
          </Tabs.List>
          <Tabs.Panel value="download" className="integration-panel">
            {directDownload}
          </Tabs.Panel>
          {tabs
            .filter(({ value }) => value !== "download")
            .map(({ value }) => (
              <Tabs.Panel
                key={value}
                value={value}
                className="integration-panel"
              >
                {selected === value && (
                  <div className="integration-files">
                    <div className="integration-panel-context">
                      {context}
                      {guide}
                    </div>
                    {instructions}
                  </div>
                )}
              </Tabs.Panel>
            ))}
        </Tabs.Root>
      </section>
    );
  }

  return (
    <section
      className="package-integration"
      id="integration"
      aria-labelledby="integration-title"
    >
      <div className="section-head">
        <h2 id="integration-title">{t(lang, "integration.title")}</h2>
        {guide}
      </div>
      {context}
      <div className="integration-files">
        {children}
        <div className="integration-controls">
          <div
            className="integration-methods"
            role="group"
            aria-label={t(lang, "integration.method")}
          >
            {methods.map((method) => (
              <button
                key={method.value}
                type="button"
                aria-pressed={selected === method.value}
                disabled={method.disabled}
                onClick={() => onChange({ mode: method.value })}
              >
                {methodLabel(method)}
              </button>
            ))}
          </div>
        </div>
        {instructions}
      </div>
    </section>
  );
}
