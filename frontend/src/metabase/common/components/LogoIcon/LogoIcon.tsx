import { PLUGIN_LOGO_ICON_COMPONENTS } from "metabase/plugins";
import { useSelector } from "metabase/redux";
import { getApplicationName } from "metabase/selectors/whitelabel";
import { useSetting } from "metabase/settings";
import { getSubpathSafeUrl } from "metabase/urls/utils";

interface LogoIconProps {
  width?: number;
  height?: number;
  dark?: boolean;
  fill?: string;
  label?: string;
}

export const DefaultLogoIcon = ({
  height = 32,
  width,
  label = "RJ",
}: LogoIconProps) => (
  <svg
    viewBox="0 0 64 64"
    role="img"
    aria-label={label}
    height={height}
    width={width ?? height}
    data-testid="main-logo"
  >
    <rect
      width="64"
      height="64"
      rx="14"
      fill="var(--mb-color-core-brand, currentColor)"
    />
    <path
      fill="none"
      stroke="white"
      strokeWidth="5.5"
      strokeLinecap="round"
      strokeLinejoin="round"
      d="M14 45V19h10a7 7 0 0 1 0 14H14m10 0 9 12m6-26h10v18a8 8 0 0 1-13 6"
    />
  </svg>
);

export function LogoIcon(props: LogoIconProps) {
  const clientLogo = useSetting("rj-brand-logo");
  const applicationName = useSelector(getApplicationName);
  const [Component] = PLUGIN_LOGO_ICON_COMPONENTS;

  if (clientLogo) {
    return (
      <img
        src={getSubpathSafeUrl(clientLogo)}
        alt={applicationName}
        height={props.height ?? 32}
        width={props.width}
        style={{ maxWidth: "100%", objectFit: "contain" }}
        data-testid="main-logo"
      />
    );
  }

  return Component ? (
    <Component {...props} />
  ) : (
    <DefaultLogoIcon {...props} label={applicationName} />
  );
}
