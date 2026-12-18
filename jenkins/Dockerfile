# Jenkins for the brick cluster (Helm chart, values.yaml): maintenance jobs for
# the brick homelab, and later build and test jobs in agent pods.
#
# Everything is baked in (plugins, kubectl, helm, the docker CLI, ssh, python3,
# and the jobs and their scripts), so the controller starts and runs jobs with
# no internet, the lesson of the 2026-09-29 outage, and an image tag pins
# exactly what runs. Built and pushed by jenkins/release.
FROM jenkins/jenkins:2.580.1-jdk21

USER root
# kubectl within one minor version of the cluster (k3s v1.36.4); helm as on the laptop.
# The docker CLI only talks to brick9000's Docker over SSH (prune-images).
ARG KUBECTL_VERSION=v1.36.4
ARG HELM_VERSION=v3.22.0
ARG DOCKER_VERSION=29.8.1
RUN apt-get update \
    && apt-get install -y --no-install-recommends openssh-client python3 python3-yaml python3-structlog \
    && rm -rf /var/lib/apt/lists/* \
    && arch=$(dpkg --print-architecture) \
    && cd /tmp \
    && curl -fsSLO "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/${arch}/kubectl" \
    && echo "$(curl -fsSL "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/${arch}/kubectl.sha256")  kubectl" | sha256sum -c - \
    && install -m 755 kubectl /usr/local/bin/kubectl \
    && curl -fsSLO "https://get.helm.sh/helm-${HELM_VERSION}-linux-${arch}.tar.gz" \
    && echo "$(curl -fsSL "https://get.helm.sh/helm-${HELM_VERSION}-linux-${arch}.tar.gz.sha256sum" | cut -d' ' -f1)  helm-${HELM_VERSION}-linux-${arch}.tar.gz" | sha256sum -c - \
    && tar -xzf "helm-${HELM_VERSION}-linux-${arch}.tar.gz" && install -m 755 "linux-${arch}/helm" /usr/local/bin/helm \
    && darch=$([ "$arch" = arm64 ] && echo aarch64 || echo x86_64) \
    && curl -fsSL "https://download.docker.com/linux/static/stable/${darch}/docker-${DOCKER_VERSION}.tgz" | tar -xz \
    && install -m 755 docker/docker /usr/local/bin/docker \
    && rm -rf /tmp/* \
    && install -d -m 755 /usr/share/brick-jenkins
# ssh refuses a config file anyone but root can write; COPY keeps the
# checkout's mode, which can be group-writable.
COPY --chmod=644 ssh_config /etc/ssh/ssh_config.d/brick.conf

USER jenkins
COPY plugins.txt /usr/share/jenkins/ref/plugins.txt
RUN jenkins-plugin-cli --plugin-file /usr/share/jenkins/ref/plugins.txt

# Last, so a job change rebuilds only this layer. seed.groovy turns each
# jobs/<name>.groovy into a job; the jobs run the scripts in bin/.
COPY --chown=root:root --chmod=644 seed.groovy /usr/share/brick-jenkins/seed.groovy
# The seed again once jobs are loaded (seed-after-load.groovy). The entrypoint
# copies ref/ into JENKINS_HOME; .override replaces an older image's copy.
COPY --chmod=644 seed-after-load.groovy /usr/share/jenkins/ref/init.groovy.d/seed-after-load.groovy.override
# Every finished build as a line in Loki, for Grafana's change markers (#90).
COPY --chmod=644 changes-listener.groovy /usr/share/jenkins/ref/init.groovy.d/changes-listener.groovy.override
COPY --chown=root:root --chmod=755 jobs /usr/share/brick-jenkins/jobs
COPY --chown=root:root --chmod=755 bin /usr/share/brick-jenkins/bin
COPY --chown=root:root --chmod=755 lib /usr/share/brick-jenkins/lib

# Stamp the image's own tag into the agent pods (build-image's tools container,
# test-brick-cicd-config) so it's set in exactly one place - values.yaml's tag,
# which jenkins/release passes here. Fail the build if it's missing rather than
# bake an empty tag. As root: the copied files are root-owned, so sed -i can't
# write its temp file as the jenkins user.
ARG BRICK_JENKINS_TAG
USER root
RUN test -n "$BRICK_JENKINS_TAG" \
    && sed -i "s/@BRICK_JENKINS_TAG@/$BRICK_JENKINS_TAG/g" \
        /usr/share/brick-jenkins/lib/build.groovy \
        /usr/share/brick-jenkins/jobs/build-bruce.groovy \
        /usr/share/brick-jenkins/jobs/build-torgo-bubble.groovy \
        /usr/share/brick-jenkins/jobs/test-brick-cicd-config.groovy \
    && ! grep -rq '@BRICK_JENKINS_TAG@' /usr/share/brick-jenkins
USER jenkins
