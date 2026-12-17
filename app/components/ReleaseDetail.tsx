import { useState } from "react";
import { Retention, retentionLabel } from "./Retention";
import {
  PackageIntegration,
  type IntegrationSelection,
} from "./PackageIntegration";
import { integrationVariants, type RegistryIndex } from "../domain/integration";
import { VersionWarning, VersionLabels } from "./VersionWarning";
import { VariantNotice } from "./VariantNotice";
import { PackageNoteText } from "./PackageNoteText";
import { describeAssets } from "../domain/assets";
import { assetLabel, packageNotes } from "../lib/asset-copy";
import { useHydrated } from "../lib/hydration";
import { Link, useSearchParams } from "react-router";
import { AssetLink, AssetInspector, Segments } from "./ui";
import {
  architectures,
  buildNotices,
  linkages,
  licenses,
  parseVariant,
  variantKey,
  type Entry,
  type Notice,
  type Variant,
} from "../domain/catalog";
import { localized } from "../i18n/routing";
import { linkageLabel, t, countLabel, type Language } from "../i18n";
import { optionMeaning } from "../lib/option-copy";
export function ReleaseDetail({
  entry,
  repo,
  lang,
  previewRegistry,
}: {
  entry: Entry;
  repo: string;
  lang: Language;
  previewRegistry?: RegistryIndex;
}) {
  const keys = Object.keys(entry.variants);
  const note = packageNotes(
    Object.entries(entry.variants).flatMap(([k, v]) =>
      describeAssets(v, parseVariant(k).linkage),
    ),
    lang,
  );
  const rows = architectures.filter((a) =>
    keys.some((k) => parseVariant(k).arch === a),
  );
  const groups = linkages
    .map((linkage) => ({
      linkage,
      licenses: licenses.filter((license) =>
        keys.some((k) => {
          const v = parseVariant(k);
          return v.linkage === linkage && v.license === license;
        }),
      ),
    }))
    .filter((g) => g.licenses.length);
  const [params, setParams] = useSearchParams();
  const hydrated = useHydrated();
  const requested = hydrated ? params.get("arch") : null;
  const arch = rows.find((a) => a === requested) ?? rows[0];
  const mobileNote = packageNotes(
    Object.entries(entry.variants)
      .filter(([k]) => parseVariant(k).arch === arch)
      .flatMap(([k, v]) => describeAssets(v, parseVariant(k).linkage)),
    lang,
  );
  const sdkVariants = integrationVariants(entry);
  const [sdkArch, setSdkArch] = useState("x64");
  const [sdkLicense, setSdkLicense] = useState("lgpl");
  const [integration, setIntegration] = useState<IntegrationSelection>({
    mode: "cmake",
    debug: true,
  });
  const sdk =
    sdkVariants.find((v) => v.arch === sdkArch && v.license === sdkLicense) ??
    sdkVariants.find((v) => v.arch === sdkArch) ??
    sdkVariants[0];
  function chooseArch(next: string) {
    const p = new URLSearchParams(params);
    p.set("arch", next);
    setParams(p, { replace: true, preventScrollReset: true });
  }
  const renderCell = (
    v: Variant | undefined,
    label: string,
    linkage: string,
  ) =>
    v ? (
      <div className="matrix-cell">
        <div className="matrix-actions">
          {describeAssets(v, linkage).map((d) => (
            <AssetLink
              key={d.kind}
              tooltip={optionMeaning(lang, d.kind)}
              asset={d.asset}
              lang={lang}
            >
              {assetLabel(d.kind, lang, true)}
            </AssetLink>
          ))}
        </div>
        <AssetInspector
          linkage={linkage}
          variant={v}
          lang={lang}
          label={label}
          date={entry.date}
        />
      </div>
    ) : (
      <span
        className="unavailable"
        aria-label={t(lang, "releaseDetail.notAvailable")}
      >
        —
      </span>
    );
  return (
    <>
      <section className="build-section">
        <div className="section-head">
          <div>
            <h2>{t(lang, "releaseDetail.buildVariants")}</h2>
            <p className="muted">
              {countLabel(lang, "common.variantCount", keys.length)}
            </p>
          </div>
          <a
            className="subtle-link"
            href={repo + "/releases/tag/" + encodeURIComponent(entry.tag)}
          >
            GitHub Release ↗
          </a>
        </div>
        <Retention lang={lang} expires={entry.expires_at} />
        <VariantNotice note={buildNotices(entry)} lang={lang} />
        <div className="mobile-architecture">
          <Segments
            label={t(lang, "common.architecture")}
            value={arch}
            options={rows.map((a) => ({
              value: a,
              label: a.toUpperCase(),
              tooltip: optionMeaning(lang, a),
            }))}
            onChange={chooseArch}
          />
        </div>
        <div
          className="build-matrix"
          style={
            {
              "--matrix-columns": groups.reduce(
                (n, g) => n + g.licenses.length,
                0,
              ),
            } as React.CSSProperties
          }
        >
          {rows.map((a, i) => (
            <section
              className={"matrix-row" + (a === arch ? " is-selected" : "")}
              key={a}
              aria-label={a.toUpperCase()}
            >
              <h3 className="matrix-arch">{a.toUpperCase()}</h3>
              {groups.map((g) => (
                <div
                  key={g.linkage}
                  className="matrix-group"
                  style={
                    {
                      "--group-columns": g.licenses.length,
                    } as React.CSSProperties
                  }
                >
                  <h4
                    className={"matrix-group-title" + (i === 0 ? " first" : "")}
                  >
                    {linkageLabel(lang, g.linkage)}
                  </h4>
                  <div className="matrix-group-grid">
                    {g.licenses.map((l) => (
                      <div key={l} className="matrix-slot">
                        <h5
                          className={
                            "matrix-license" + (i === 0 ? " first" : "")
                          }
                        >
                          {l.toUpperCase()}
                        </h5>
                        {renderCell(
                          entry.variants[variantKey(a, g.linkage, l)],
                          a.toUpperCase() +
                            " · " +
                            linkageLabel(lang, g.linkage, true) +
                            " · " +
                            l.toUpperCase(),
                          g.linkage,
                        )}
                      </div>
                    ))}
                  </div>
                </div>
              ))}
            </section>
          ))}
        </div>
        <noscript>
          <style>
            {
              ".matrix-row{display:grid!important}.mobile-architecture{display:none!important}.matrix-note-all{display:inline!important}.matrix-note-current{display:none!important}"
            }
          </style>
        </noscript>
        {note && (
          <p className="matrix-note muted">
            <span className="matrix-note-all">
              <PackageNoteText note={note} lang={lang} />
            </span>
            <span className="matrix-note-current">
              <PackageNoteText note={mobileNote} lang={lang} />
            </span>
          </p>
        )}
      </section>
      {sdk && (
        <PackageIntegration
          entry={entry}
          variant={sdk.variant}
          arch={sdk.arch}
          license={sdk.license}
          repository={repo}
          lang={lang}
          previewRegistry={previewRegistry}
          selection={integration}
          onChange={(update) =>
            setIntegration((current) => ({ ...current, ...update }))
          }
        >
          <div className="integration-variant-options">
            <Segments
              label={t(lang, "integration.architecture")}
              value={sdk.arch}
              options={architectures
                .filter((a) => sdkVariants.some((v) => v.arch === a))
                .map((a) => ({
                  value: a,
                  label: a.toUpperCase(),
                  tooltip: optionMeaning(lang, a),
                }))}
              onChange={(a) => {
                setSdkArch(a);
                setSdkLicense(
                  sdkVariants.find(
                    (v) => v.arch === a && v.license === sdk.license,
                  )?.license ?? sdkVariants.find((v) => v.arch === a)!.license,
                );
              }}
            />
            <Segments
              label={t(lang, "integration.license")}
              value={sdk.license}
              options={licenses
                .filter((l) =>
                  sdkVariants.some(
                    (v) => v.arch === sdk.arch && v.license === l,
                  ),
                )
                .map((l) => ({
                  value: l,
                  label: l.toUpperCase(),
                  tooltip: optionMeaning(lang, l),
                }))}
              onChange={setSdkLicense}
            />
          </div>
        </PackageIntegration>
      )}
    </>
  );
}
export function EntryLinks({
  entries,
  lang,
}: {
  entries: {
    tag: string;
    date: string;
    expires_at?: string;
    upstream: string;
    warning?: readonly Notice[];
    lts?: boolean;
    latest?: boolean;
    channel?: Entry["channel"];
    kind?: "version" | "build";
  }[];
  lang: Language;
}) {
  return (
    <div className="release-list">
      {entries.map((e) => (
        <div className="release-row" key={e.tag}>
          <div className="release-name">
            <Link
              className="release-row-target"
              to={localized(
                lang,
                e.kind === "version"
                  ? "/releases/" + e.upstream + "/"
                  : "/build/" + e.tag + "/",
              )}
            >
              <strong>{e.upstream}</strong>
              <VersionLabels
                lang={lang}
                lts={e.lts}
                latest={e.latest}
                snapshot={e.channel === "master"}
              />
            </Link>
            <VersionWarning warning={e.warning} lang={lang} />
            <span className="muted mono">{e.tag}</span>
            {e.channel === "master" && (
              <span className="muted">
                {retentionLabel(lang, e.expires_at)}
              </span>
            )}
          </div>
          <time>{e.date}</time>
          <span aria-hidden>{e.kind === "version" ? "→" : "↗"}</span>
        </div>
      ))}
    </div>
  );
}

export function SectionJump({
  id,
  children,
}: {
  id: string;
  children: React.ReactNode;
}) {
  return (
    <a
      href={"#" + id}
      onClick={(e) => {
        if (e.button !== 0 || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey)
          return;
        const section = document.getElementById(id);
        if (!section) return;
        e.preventDefault();
        section.scrollIntoView({ block: "start" });
      }}
    >
      {children} ↓
    </a>
  );
}
