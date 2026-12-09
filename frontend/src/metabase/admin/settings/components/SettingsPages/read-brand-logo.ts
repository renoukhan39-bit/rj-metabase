import { t } from "ttag";

/** Read a PNG for the branding setting. The server also validates the decoded image. */
export function readBrandLogo(file: File): Promise<string> {
  if (file.type !== "image/png" || !file.size || file.size > 256 * 1024) {
    return Promise.reject(new Error(t`Choose a PNG up to 256 KiB.`));
  }

  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    const fail = () =>
      reject(new Error(t`The file could not be read. Choose it again.`));
    reader.onerror = fail;
    reader.onabort = fail;
    reader.onload = () => {
      if (typeof reader.result === "string") {
        resolve(reader.result);
      } else {
        fail();
      }
    };
    reader.readAsDataURL(file);
  });
}
