(require '[clojure.edn :as edn]
         '[clojure.java.io :as io])

(let [deps (:deps (edn/read-string (slurp "deps.edn")))]
  (doseq [[coordinate directory library resource]
          '[[io.github.camsaul/toucan2 "toucan2" toucan2.core "toucan2/core.clj"]
            [redux/redux "redux" redux.core "redux/core.cljc"]
            [io.github.eerohele/pp "pp" me.flowthing.pp "me/flowthing/pp.cljc"]
            [io.github.metabase/macaw "macaw" macaw.core "macaw/core.clj"]
            [metabase/saml20-clj "saml20-clj" saml20-clj.core "saml20_clj/core.clj"]
            [metabase/connection-pool "connection-pool" metabase.connection-pool "metabase/connection_pool.clj"]
            [metabase/throttle "throttle" throttle.core "throttle/core.clj"]]]
    (let [root (str "vendor/" directory)
          dependency (get deps coordinate)
          expected (.getCanonicalFile (io/file root "src" resource))]
      (assert (= root (:local/root dependency)) (str coordinate " local root"))
      (assert (not-any? dependency [:git/url :git/sha :sha :git/tag :mvn/version])
              (str coordinate " external coordinate"))
      (assert (map? (edn/read-string (slurp (io/file root "deps.edn")))) root)
      (assert (= expected (some-> (io/resource resource) io/file .getCanonicalFile))
              (str coordinate " classpath source"))
      (require library)
      (println "Loaded" library "from" root))))

(import 'com.metabase.macaw.AstWalker)
(println "Loaded" com.metabase.macaw.AstWalker)
