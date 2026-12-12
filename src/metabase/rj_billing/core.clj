(ns metabase.rj-billing.core
  "Opt-in per-instance metering. Workspace identity and service credentials are operator settings."
  (:require
   [cheshire.core :as json]
   [clj-http.client :as http]
   [clojure.string :as str]
   [metabase.config.core :as config]
   [methodical.core :as methodical]
   [toucan2.core :as t2]
   [toucan2.pipeline :as pipeline]))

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
      200 (when-not (true? (get (json/parse-string (:body response)) "allowed"))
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
                      [:not-in :collection_id {:select [:id] :from [:collection] :where [:= :is_sample true]}]]]}))

(def ^:private resources
  {:model/User      ["users" #(t2/count :model/User :is_active true :id [:not= config/internal-mb-user-id])]
   :model/Database  ["databases" #(t2/count :model/Database :is_sample false :is_audit false)]
   :model/Dashboard ["dashboards" customer-dashboard-count]})

(def ^:dynamic ^:private *metering* #{})

(defn- meter-write [next-method rf query-type model parsed-args resolved-query]
  (let [write! #(next-method rf query-type model parsed-args resolved-query)
        [metric count-active] (resources model)]
    ;; Toucan can upgrade a write to return instances. Meter the enclosing mutation just once.
    (if (or (contains? *metering* model) (nil? metric))
      (write!)
      (binding [*metering* (conj *metering* model)]
        (t2/with-transaction [_conn]
          ;; Serialize concurrent creates on a stable app DB row, including across server processes.
          (t2/select-one [:model/User :id] {:order-by [[:id :asc]] :limit 1 :for :update})
          (let [before (count-active)
                result (write!)
                after  (count-active)]
            (when (not= before after)
              (authorize! "observe" {:metric metric :before before :after after}))
            result))))))

(defonce ^:private installation
  (delay
    (doseq [model (keys resources)
            operation [:toucan.query-type/insert.* :toucan.query-type/update.* :toucan.query-type/delete.*]]
      (methodical/add-aux-method-with-unique-key!
       #'pipeline/transduce-query :around [operation model :default] meter-write ::workspace-limit))))

(defn install!
  "Install transactional quota checks only for an operator-enabled deployment."
  []
  (when (enabled?)
    (force installation)))
