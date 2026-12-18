// Build torgo's speech bubble firmware (operations-ivy/torgo's bubble/, an
// Arduino sketch for the ESP32-C6 on torgo's USB) from a branch, in a throwaway
// pod on bricktop, keep the image as this build's artifact, then flash it
// through torgo (jenkins-gate flash-bubble). The versions come from the
// branch's bubble/build.yaml.
// param BRANCH= Branch of torgo to build (empty: main)
// param FLASH=true Flash the bubble on torgo once it's built
pipeline {
    agent none
    options { disableConcurrentBuilds(); timestamps(); timeout(time: 60, unit: 'MINUTES') }
    stages {
        stage('Build') {
            agent {
                kubernetes {
                    defaultContainer 'build'
                    // This Jenkins image: git, Python 3 and PyYAML for bin/build-torgo-bubble,
                    // which downloads arduino-cli and the ESP32 core (about 1 GB) each run.
                    // No service-account token (values.yaml): the build can't touch the cluster.
                    yaml '''
apiVersion: v1
kind: Pod
spec:
  # bricktop, the amd64 i9: heavy compute goes there (docs/working-agreements.md).
  nodeSelector:
    kubernetes.io/arch: amd64
  tolerations:
    - {key: chuck.io/amd64, operator: Exists, effect: NoSchedule}
  containers:
    - name: build
      image: docker.io/whitepatrick/brick-jenkins:@BRICK_JENKINS_TAG@
      command: [sleep]
      args: [infinity]
      resources:
        requests: {cpu: "2", memory: 1Gi}
        limits: {cpu: "8", memory: 4Gi}
'''
                }
            }
            steps {
                script {
                    // build-torgo-bubble checks BRANCH; this name is only for the list of builds.
                    currentBuild.displayName = "#${currentBuild.number} ${params.BRANCH ?: 'main'}" +
                            (params.FLASH ? '' : ' (no flash)')
                    plasma('build') {
                        sh 'rm -rf out work && /usr/share/brick-jenkins/bin/build-torgo-bubble out'
                    }
                }
            }
            post {
                success {
                    archiveArtifacts artifacts: 'out/*', fingerprint: true
                    stash name: 'bubble', includes: 'out/torgo-bubble.bin'
                }
            }
        }
        stage('Flash') {
            when { expression { params.FLASH } }
            // The controller: it has Jenkins' SSH key.
            agent { label 'built-in' }
            steps {
                script {
                    plasma('deploy') {
                        sh 'rm -rf out'
                        unstash 'bubble'
                        sh '/usr/share/brick-jenkins/bin/flash-torgo-bubble out/torgo-bubble.bin'
                    }
                }
            }
        }
    }
}
