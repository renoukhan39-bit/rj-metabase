export const RJ_PROJECT_URL = "https://github.com/renoukhan39-bit/rj-metabase";
export const RJ_SUPPORT_URL = RJ_PROJECT_URL + "/issues";

export const getHelpUrl = (
  premium: boolean,
  versionTag: string = "latest",
  diag?: string,
) => {
  if (!premium) {
    return RJ_SUPPORT_URL;
  }
  let helpUrl = `https://www.metabase.com/help-premium?utm_source=in-product&utm_medium=menu&utm_campaign=help&instance_version=${versionTag}`;

  if (diag) {
    helpUrl += `&diag=${diag}`;
  }

  return helpUrl;
};
