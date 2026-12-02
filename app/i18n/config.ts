// The registry is the source of truth for language names, URLs, HTML lang and Intl.
// Add translations and docs alongside a new entry before enabling another language.
export const languageRegistry = {
  en: { name: "English", locale: "en", prefix: "" },
  zh: { name: "简体中文", locale: "zh-CN", prefix: "/zh" },
} as const;

export type Language = keyof typeof languageRegistry;
export const languages = Object.keys(languageRegistry) as Language[];
export const defaultLanguage: Language = "en";
export const locale: Record<Language, string> = Object.fromEntries(
  languages.map((code) => [code, languageRegistry[code].locale]),
) as Record<Language, string>;

export function isLanguage(value: string): value is Language {
  return Object.hasOwn(languageRegistry, value);
}

export function language(value?: string): Language {
  return value && isLanguage(value) ? value : defaultLanguage;
}
