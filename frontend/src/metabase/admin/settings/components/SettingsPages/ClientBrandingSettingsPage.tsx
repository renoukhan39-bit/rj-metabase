import { useState } from "react";
import { t } from "ttag";

import { useAdminSetting, useSetting } from "metabase/settings";
import {
  AdminSettingInput,
  SettingsPageWrapper,
  SettingsSection,
} from "metabase/settings-components";
import { Button, FileInput, Group, Stack, TextInput } from "metabase/ui";
import { clientPalette } from "metabase/ui/colors/colors";
import { getSubpathSafeUrl } from "metabase/urls/utils";
import type { ClientBrandColors } from "metabase-types/api/color-settings";

import { SiteUrlWidget } from "../widgets/SiteUrlWidget";

import { readBrandLogo } from "./read-brand-logo";

function LogoSettings() {
  const { value, updateSetting, isLoading } = useAdminSetting("rj-brand-logo");
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string>();

  async function upload(file: File | null) {
    if (!file) {
      return;
    }
    setError(undefined);
    setPending(true);
    try {
      const data = await readBrandLogo(file);
      await updateSetting({ key: "rj-brand-logo", value: data });
    } catch (cause) {
      setError(
        cause instanceof Error ? cause.message : t`Unable to upload logo.`,
      );
    } finally {
      setPending(false);
    }
  }

  return (
    <SettingsSection title={t`Logo`}>
      <img
        src={value ? getSubpathSafeUrl(value) : "app/assets/img/logo.svg"}
        alt={t`Current logo`}
        style={{ maxWidth: 200, maxHeight: 64, alignSelf: "start" }}
      />
      <FileInput
        label={t`Upload a logo`}
        description={t`PNG up to 256 KiB and 1024 × 1024 pixels.`}
        placeholder={t`Choose a file`}
        accept="image/png"
        value={null}
        onChange={upload}
        disabled={isLoading || pending}
        error={error}
      />
      {value && (
        <Button
          w="fit-content"
          variant="subtle"
          disabled={pending}
          onClick={() => updateSetting({ key: "rj-brand-logo", value: null })}
        >
          {t`Restore default logo`}
        </Button>
      )}
    </SettingsSection>
  );
}

function ColorFields({
  colors,
  saving,
  onSave,
}: {
  colors: ClientBrandColors;
  saving: boolean;
  onSave: (colors: ClientBrandColors) => void;
}) {
  const [primary, setPrimary] = useState(colors.brand);
  const [accent, setAccent] = useState(colors.accent0);
  return (
    <Stack>
      <Group>
        <TextInput
          label={t`Primary color`}
          type="color"
          value={primary}
          onChange={(event) => setPrimary(event.currentTarget.value)}
        />
        <TextInput
          label={t`Chart accent`}
          type="color"
          value={accent}
          onChange={(event) => setAccent(event.currentTarget.value)}
        />
      </Group>
      <Button
        w="fit-content"
        loading={saving}
        disabled={primary === colors.brand && accent === colors.accent0}
        onClick={() => onSave({ brand: primary, accent0: accent })}
      >
        {t`Save colors`}
      </Button>
    </Stack>
  );
}

export function ClientBrandingSettingsPage() {
  const { value, updateSetting, updateSettingResult } =
    useAdminSetting("rj-brand-colors");
  const licensedColors = useSetting("application-colors");
  const colors = clientPalette(licensedColors, value);
  return (
    <SettingsPageWrapper title={t`Client branding`}>
      <SettingsSection title={t`Product name`}>
        <AdminSettingInput
          name="rj-brand-name"
          title={t`Display name`}
          inputType="text"
        />
      </SettingsSection>
      <LogoSettings />
      <SettingsSection title={t`Brand colors`}>
        <ColorFields
          key={colors.brand + colors.accent0}
          colors={colors}
          saving={updateSettingResult.isLoading}
          onSave={(next) =>
            updateSetting({ key: "rj-brand-colors", value: next })
          }
        />
        {value && (
          <Button
            variant="subtle"
            w="fit-content"
            disabled={updateSettingResult.isLoading}
            onClick={() =>
              updateSetting({ key: "rj-brand-colors", value: null })
            }
          >
            {t`Restore default colors`}
          </Button>
        )}
      </SettingsSection>
      <SettingsSection
        title={t`Custom domain`}
        description={t`Point your domain at the deployment and configure HTTPS, then enter the public URL used for links and redirects.`}
      >
        <SiteUrlWidget />
      </SettingsSection>
    </SettingsPageWrapper>
  );
}
