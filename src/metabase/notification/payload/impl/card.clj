(ns metabase.notification.payload.impl.card
  (:require
   [metabase.channel.email.result-attachment :as email.result-attachment]
   [metabase.channel.render.core :as channel.render]
   [metabase.channel.shared :as channel.shared]
   [metabase.events.core :as events]
   [metabase.notification.db :as notification.db]
   [metabase.notification.models :as models.notification]
   [metabase.notification.payload.core :as notification.payload]
   [metabase.notification.payload.execute :as notification.execute]
   [metabase.notification.payload.impl.dashboard :as notification.dashboard]
   [metabase.notification.send :as notification.send]
   [metabase.util :as u]
   [metabase.util.date-2 :as u.date]
   [metabase.util.i18n :refer [tru]]
   [metabase.util.log :as log]
   [metabase.util.malli :as mu]
   [metabase.visualization-settings.ui-logic :as ui-logic])
  (:import
   (java.time Instant LocalDate Period ZoneId)
   (java.time.temporal ChronoField TemporalAccessor)))

(set! *warn-on-reflection* true)

(def ^:private periods
  {:day     (Period/ofDays 1)
   :week    (Period/ofWeeks 1)
   :month   (Period/ofMonths 1)
   :quarter (Period/ofMonths 3)
   :year    (Period/ofYears 1)})

(defn- period-step [{:keys [base_type effective_type unit]}]
  (let [t    (keyword (or effective_type base_type))
        unit (keyword unit)]
    (when (isa? t :type/HasDate)
      (if (and (isa? t :type/Date) (or (nil? unit) (= :default unit)))
        (:day periods)
        (periods unit)))))

(defn- local-date ^LocalDate [value ^ZoneId zone]
  (let [v (if (string? value) (u.date/parse value) value)]
    (when (instance? TemporalAccessor v)
      (cond
        (.isSupported ^TemporalAccessor v ChronoField/INSTANT_SECONDS)
        (LocalDate/ofInstant (Instant/from v) zone)

        (.isSupported ^TemporalAccessor v ChronoField/EPOCH_DAY)
        (LocalDate/from v)))))

(defn- completed-pair [rows date-col ^Period step ^ZoneId zone ^LocalDate today]
  ;; Use the breakout's start date, which also respects the question's start of week.
  (reduce (fn [pair row]
            (if-let [start (local-date (nth row date-col nil) zone)]
              (let [end      (.plus start step)
                    next-end (.plus end step)
                    slot     (cond
                               (.isAfter end today) nil
                               (.isAfter next-end today) :current
                               (.isAfter (.plus next-end step) today) :previous)]
                (if slot
                  (assoc pair slot (if (contains? pair slot) ::duplicate [start (nth row (- 1 date-col) nil)]))
                  pair))
              ;; A null date from an ungrouped bucket cannot belong to either period.
              pair))
          {} rows))

(defn- compare-periods [{:keys [previous current]} ^Period step {:keys [send_condition change_bps]}]
  (when (and (vector? previous) (vector? current)
             (= (.plus ^LocalDate (first previous) step) (first current))
             (every? u/real-number? [(second previous) (second current)])
             (not (zero? (second previous))))
    (let [[prior-date prior] previous
          [date value]       current
          delta              (- (bigdec value) (bigdec prior))
          up?                (= :change_up (keyword send_condition))
          met?               (>= (* 10000M (if up? delta (- delta)))
                                 (* change_bps (abs (bigdec prior))))]
      {:met             met?
       :previous_period (str prior-date)
       :current_period  (str date)
       :previous_value  prior
       :current_value   value
       :threshold_bps   change_bps
       :direction       (if up? "up" "down")
       :summary         (when met?
                          (if up?
                            (tru "Rose from {0} to {1} (threshold {2}%)." prior value (/ change_bps 100M))
                            (tru "Dropped from {0} to {1} (threshold {2}%)." prior value (/ change_bps 100M))))})))

(defn- period-change [part timezone alert ^Instant now]
  (let [{:keys [data] :as result} (:result (channel.shared/maybe-realize-data-rows part))
        {:keys [cols rows results_timezone rows_truncated]} data]
    (when (and (= 2 (count cols)) (not (true? rows_truncated))
               (not (and (number? rows_truncated) (pos? rows_truncated)))
               (not (:notification/truncated? result)) (not (:render/too-large? result)))
      (let [date-col (if (period-step (first cols)) 0 1)
            step     (period-step (nth cols date-col))
            metric   (nth cols (- 1 date-col))]
        (when (and step (isa? (keyword (or (:effective_type metric) (:base_type metric))) :type/Number)
                   (not (isa? (keyword (:semantic_type metric)) :Relation/*)))
          (let [zone  (ZoneId/of (or results_timezone timezone "UTC"))
                today (LocalDate/ofInstant now zone)]
            (compare-periods (completed-pair rows date-col step zone today) step alert)))))))

(mu/defmethod notification.payload/payload :notification/card
  [{:keys [creator_id payload subscriptions] :as _notification-info} :- ::notification.payload/Notification]
  (log/with-context {:card_id (:card_id payload)}
    (let [card-id     (:card_id payload)
          part        (notification.execute/execute-card creator_id card-id)
          card        (notification.db/card card-id)
          card-result (:result part)
          timezone    (channel.render/defaulted-timezone card)
          result-part (email.result-attachment/card-attachment-part payload part)]
      (when (not= :completed (:status card-result))
        (throw (ex-info (format "Failed to execute card with error: %s" (:error card-result))
                        {:card_id card-id
                         :status (:status card-result)
                         :error  (:error card-result)})))
      (cond-> {:card_part          part
               :card               card
               :timezone           timezone
               :download_levels    (email.result-attachment/download-levels [result-part] creator_id)
               :metadata_providers (email.result-attachment/metadata-providers [result-part])
               :style              {:color_text_dark   channel.render/color-text-dark
                                    :color_text_light  channel.render/color-text-light
                                    :color_text_medium channel.render/color-text-medium}
               :notification_card  payload
               :subscriptions      subscriptions}
        (#{:change_up :change_down} (keyword (:send_condition payload)))
        (assoc :period_change (period-change part timezone payload (Instant/now)))))))

(defn- goal-met? [{:keys [send_condition], :as notification_card} card_part]
  (let [goal-comparison      (if (= :goal_above (keyword send_condition)) >= <)
        goal-val             (ui-logic/find-goal-value card_part)
        comparison-col-rowfn (ui-logic/make-goal-comparison-rowfn (:card card_part)
                                                                  (get-in card_part [:result :data]))]
    (when-not (and goal-val comparison-col-rowfn)
      (throw (ex-info "Unable to compare results to goal"
                      {:notification_card  notification_card
                       :result card_part})))
    (boolean
     (some (fn [row]
             (goal-comparison (comparison-col-rowfn row) goal-val))
           (get-in card_part [:result :data :rows])))))

(mu/defmethod notification.payload/skip-reason :notification/card
  [{:keys [payload]}]
  (let [{:keys [notification_card card_part]} payload
        send-condition                        (:send_condition notification_card)]
    (cond
      (-> notification_card :card :archived true?)
      :archived

      (= :has_result send-condition)
      (when (notification.execute/is-card-empty? card_part)
        :empty)

      (#{:change_up :change_down} send-condition)
      (cond
        (nil? (:period_change payload)) :periods-unavailable
        (not (get-in payload [:period_change :met])) :change-not-met)

      (#{:goal_above :goal_below} send-condition)
      (when (not (goal-met? notification_card card_part))
        :goal-not-met)

      :else
      (let [^String error-text (format "Unrecognized alert with condition '%s'" send-condition)]
        (throw (IllegalArgumentException. error-text))))))

(mu/defmethod notification.send/do-after-notification-sent :notification/card
  [{:keys [id creator_id handlers] :as notification-info} :- ::models.notification/FullyHydratedNotification
   notification-payload
   skipped?]
  (when (and (-> notification-info :payload :send_once)
             (not skipped?))
    (log/info "Archiving due to send_once")
    (models.notification/update-notifications! [{:id (:id notification-info) :active false}]))
  (try
    (when-let [rows (-> notification-payload :payload :card_part :result :data :rows)]
      (notification.payload/cleanup! rows))
    (catch Exception e
      (log/warn "Error cleaning up temp files for notification" id ":" (ex-message e))))
  (when-not skipped?
    (events/publish-event! :event/alert-send
                           {:id      id
                            :user-id creator_id
                            :object  {:recipients (notification.dashboard/handlers->audit-recipients handlers)
                                      :filters    (-> notification-info :alert :parameters)}})))
