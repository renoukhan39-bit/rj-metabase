(ns metabase.appearance.core
  (:require
   [metabase.appearance.settings]
   [potemkin :as p]))

(comment metabase.appearance.settings/keep-me)

(defn application-name
  "The product name displayed by this distribution."
  []
  (or (metabase.appearance.settings/rj-brand-name)
      (metabase.appearance.settings/application-name)))

(p/import-vars
 [metabase.appearance.settings
  application-color
  application-colors
  application-favicon-url
  application-font
  application-font-files
  application-logo-url
  custom-formatting
  custom-homepage
  custom-homepage-dashboard
  custom-illustration-settings
  example-dashboard-id
  help-link
  help-link-custom-destination
  illustration-image
  landing-page
  landing-page-illustration
  landing-page-illustration-custom
  loading-message
  login-page-illustration
  login-page-illustration-custom
  no-data-illustration
  no-data-illustration-custom
  no-object-illustration
  no-object-illustration-custom
  rj-brand-logo
  secondary-chart-color
  served-image-settings
  show-homepage-data
  show-homepage-pin-message
  show-metabase-links
  show-metabot
  site-name
  site-name!])
