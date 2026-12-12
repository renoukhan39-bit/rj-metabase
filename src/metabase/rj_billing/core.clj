(ns metabase.rj-billing.core
  "Opt-in per-instance metering. Workspace identity and service credentials are operator settings."
  (:require
   [cheshire.core :as json]
   [clj-http.client :as http]
   [clojure.string :as str]
   [metabase.app-db.core :as mdb]
   [metabase.config.core :as config]
   [metabase.initialization-status.core :as init-status]
   [methodical.core :as methodical]
   [toucan2.core :as t2]
   [toucan2.pipeline :as t2.pipeline])
  (:import
   (java.nio.charset StandardCharsets)
   (java.security MessageDigest)))

(set! *warn-on-reflection* true)

(defn- enabled? []
  (not (str/blank? (System/getenv "RJ_BILLING_URL"))))

(defn- authorize! [operation data]
  (let [url (str (System/getenv "RJ_BILLING_URL") "/api/workspaces/"
                 (System/getenv "RJ_WORKSPACE_ID") "/" operation)
        response (try
                   (http/post url {:headers          {"Authorization" (str "Bearer " (System/getenv "RJ_BILLING_KEY"))}
                                   :body             (json/generate-string data)
                                   :content-type     :json
                                   :redirect-strategy :none
                                   :conn-timeout     2000
                                   :socket-timeout   3000
                                   :throw-exceptions false})
                   (catch Exception _ nil))]
    (case (:status response)
      200 (when-not (try
                      (true? (get (json/parse-string (:body response)) "allowed"))
                      (catch Exception _ false))
            (throw (ex-info "Unable to verify the workspace plan." {:status-code 503})))
      402 (throw (ex-info "Workspace plan limit reached. Upgrade your plan to continue." {:status-code 402}))
      (throw (ex-info "Workspace billing unavailable." {:status-code 503})))))

(defn consume-ai!
  "Debit one accepted prompt before starting the response stream."
  []
  (when (enabled?)
    (authorize! "consume" {:action "ai_query"})))

(defn- customer-dashboard-count []
  ;; Sample dashboards are provisioned by Metabase itself. Root dashboards have a null collection.
  (t2/count :model/Dashboard
            {:where [:and [:= :archived false]
                     [:or [:= :collection_id nil]
                      [:not-in :collection_id
                       ^:allow-subquery {:select [:id] :from [:collection] :where [:= :is_sample true]}]]]}))

(def ^:private resources
  {:model/User      ["users" #(t2/count :model/User :is_active true :id [:not= config/internal-mb-user-id])]
   :model/Database  ["databases" #(t2/count :model/Database :is_sample false :is_audit false)]
   :model/Dashboard ["dashboards" customer-dashboard-count]})

(defn- service-request? [request]
  (let [key    (System/getenv "RJ_BILLING_KEY")
        header (get-in request [:headers "authorization"])]
    (and (<= 32 (count key))
         (string? header)
         (MessageDigest/isEqual (.getBytes (str "Bearer " key) StandardCharsets/UTF_8)
                                (.getBytes ^String header StandardCharsets/UTF_8)))))

(defn wrap-usage
  "Read committed capacity for this instance only. A browser session cannot authorize this call."
  [handler]
  (fn [request respond raise]
    (if (and (= "/api/rj-billing/usage" (:uri request)) (= :get (:request-method request)) (enabled?))
      (respond
       (cond
         (not (service-request? request)) {:status 401 :body {:error "Service authentication required"}}
         (not (init-status/complete?))    {:status 503 :body {:error "Metabase is starting"}}
         :else
         {:status  200
          :headers {"Cache-Control" "no-store"}
          :body    {:workspaceId (System/getenv "RJ_WORKSPACE_ID")
                    :usage       (into {} (for [[metric count-active] (vals resources)]
                                            [metric (count-active)]))}}))
      (handler request respond raise))))

(defn- meter-write! [model write!]
  ;; Toucan can upgrade a write to return instances. Track each model once per transaction,
  ;; including batches and nested writes, and check its net change before the outer commit.
  (if (or (not (enabled?))
          (not (init-status/complete?))
          (contains? (some-> (mdb/transaction-state) deref ::tracked) model))
    (write!)
    (t2/with-transaction [_conn]
      (let [state                 (mdb/transaction-state)
            [metric count-active] (resources model)]
        ;; Serialize concurrent creates on a stable app DB row, including across server processes.
        (when-not (::tracked @state)
          (t2/select-one [:model/User :id] {:order-by [[:id :asc]] :limit 1 :for :update}))
        (swap! state update ::tracked (fnil conj #{}) model)
        (let [before (count-active)]
          (mdb/do-before-commit
           (fn []
             (let [after (count-active)]
               (when (> after before)
                 (authorize! "observe" {:metric metric :before before :after after}))))))
        (write!)))))

(methodical/defmethod t2.pipeline/transduce-query :around [:toucan.statement-type/DML :model/User :default]
  [rf query-type model parsed-args resolved-query]
  (meter-write! model #(next-method rf query-type model parsed-args resolved-query)))

(methodical/defmethod t2.pipeline/transduce-query :around [:toucan.statement-type/DML :model/Database :default]
  [rf query-type model parsed-args resolved-query]
  (meter-write! model #(next-method rf query-type model parsed-args resolved-query)))

(methodical/defmethod t2.pipeline/transduce-query :around [:toucan.statement-type/DML :model/Dashboard :default]
  [rf query-type model parsed-args resolved-query]
  (meter-write! model #(next-method rf query-type model parsed-args resolved-query)))
