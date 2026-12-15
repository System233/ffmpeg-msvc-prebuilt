import { VersionLabels } from "../components/VersionWarning";
import { HistoryBack } from "../components/HistoryBack";
import { useLoaderData, useParams } from "react-router";
import type { LoaderFunctionArgs } from "react-router";
import {
  entries,
  findBuild,
  repo,
  majorEntries,
  localRegistry,
  latest,
} from "../domain/catalog.server";
import {
  ReleaseDetail,
  EntryLinks,
  SectionJump,
} from "../components/ReleaseDetail";
import { majorVersion } from "../domain/catalog";
import { language, t } from "../i18n";
import { integrationVariants } from "../domain/integration";

export function loader({ params }: LoaderFunctionArgs) {
  const version = params.version ?? "";
  const records = entries("releases/" + version);
  const entry = records[0] ?? findBuild(version);
  if (!entry) throw new Response("Not found", { status: 404 });
  const related =
    entry.channel === "release"
      ? majorEntries(majorVersion(entry.upstream))
      : [];
  const latestTag = latest().options.find((o) => o.channel === "release")?.tag;
  const versions = related.flatMap((v) =>
    (v.version === entry.upstream ? v.records : v.records.slice(0, 1))
      .filter((record) => record.tag !== entry.tag)
      .map((record) => ({
        tag: record.tag,
        date: record.date,
        upstream: record.upstream,
        lts: record.lts,
        latest: record.tag === latestTag,
        warning: record.warning,
        kind:
          v.version === entry.upstream
            ? ("build" as const)
            : ("version" as const),
      })),
  );
  return { entry, versions, repo, latestTag, previewRegistry: localRegistry() };
}
export const meta = ({
  data,
  params,
}: {
  data?: ReturnType<typeof loader>;
  params: Record<string, string | undefined>;
}) => [
  {
    title:
      "FFmpeg " +
      (data?.entry.upstream ??
        t(language(params.lang), "seo.releaseFallback")) +
      " | MSVC Prebuilt",
  },
];

export default function Version() {
  const { entry, versions, repo, latestTag, previewRegistry } =
      useLoaderData<typeof loader>(),
    lang = language(useParams().lang);
  return (
    <>
      <div className="page-head">
        <HistoryBack
          lang={lang}
          parent="/releases/"
          parentLabel={t(lang, "version.backToAllVersions")}
        />
        <div className="version-heading">
          <h1>FFmpeg {entry.upstream}</h1>
          <VersionLabels
            lang={lang}
            lts={entry.lts}
            latest={entry.channel === "release" && entry.tag === latestTag}
            snapshot={entry.channel === "master"}
          />
        </div>
        <div className="meta-line">
          <time>{entry.date}</time>
          <span className="mono">{entry.tag}</span>
          {integrationVariants(entry).length > 0 && (
            <SectionJump id="integration">
              {t(lang, "integration.title")}
            </SectionJump>
          )}
          {versions.length > 0 && (
            <SectionJump id="history">
              {t(lang, "version.otherVersions")}
            </SectionJump>
          )}
        </div>
      </div>
      <ReleaseDetail
        key={entry.tag}
        entry={entry}
        repo={repo}
        lang={lang}
        previewRegistry={previewRegistry}
      />
      {versions.length > 0 && (
        <section className="history" id="history">
          <h2>{t(lang, "version.otherVersions")}</h2>
          <EntryLinks entries={versions} lang={lang} />
        </section>
      )}
    </>
  );
}
