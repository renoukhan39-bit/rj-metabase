(ns prep
  (:refer-clojure :exclude [compile])
  (:require [clojure.tools.build.api :as build]))

(defn compile
  "Compile the Java sources for use as a tools.deps local dependency."
  [_]
  (build/javac {:src-dirs ["java"]
                :class-dir "target/classes"
                :basis (build/create-basis {:project "deps.edn"})
                :javac-opts ["--release" "11" "-Xlint:-options"]}))
