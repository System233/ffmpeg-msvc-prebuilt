import {
  language,
  languageRegistry,
  isLanguage,
  type Language,
} from "./config";

function leadingLanguage(path: string): Language | undefined {
  const first = /^\/([^/]+)(?:\/|$)/.exec(path)?.[1];
  return first && isLanguage(first) ? first : undefined;
}

export function stripLanguage(path: string) {
  const code = leadingLanguage(path);
  return code ? path.slice(code.length + 1) || "/" : path;
}

export function pathLanguage(path: string) {
  return language(leadingLanguage(path));
}

export function localized(lang: string, path: string) {
  const prefix = languageRegistry[language(lang)].prefix;
  return prefix + (path.startsWith("/") ? path : "/" + path);
}
