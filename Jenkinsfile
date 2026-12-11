// Tests, then deploys to this same box and restarts the app.
// The app listens on 127.0.0.1:$PORT; a Cloudflare Tunnel ingress
// ($PUBLIC_HOST -> http://localhost:$PORT) provides the public HTTPS address.
//
// Needs four "Secret text" credentials in Jenkins:
//   live-translator-openai-key   the OpenAI API key
//   live-translator-soniox-key   the Soniox API key
//   live-translator-password     the password asked for when opening the page
//   live-translator-azure-speech-key  Azure Speech key for the tutor's Katja voice
pipeline {
  agent any

  environment {
    DEPLOY_DIR = '/opt/live-translator'
    PUBLIC_HOST = 'translate.sherifs.de'
    PORT = '6304'
    AZURE_SPEECH_REGION = 'germanywestcentral'  // region of the Azure Speech resource
  }

  // Builds on every push: GitHub calls https://jenkins.sherifs.de/github-webhook/ (repo webhook).
  triggers { githubPush() }

  options {
    timestamps()
    disableConcurrentBuilds()
    timeout(time: 10, unit: 'MINUTES')
  }

  stages {
    stage('Checkout') {
      steps { checkout scm }
    }

    stage('Test') {
      steps { sh 'python3 test_server.py' }
    }

    stage('Deploy') {
      steps {
        withCredentials([
          string(credentialsId: 'live-translator-openai-key', variable: 'OPENAI_API_KEY'),
          string(credentialsId: 'live-translator-soniox-key', variable: 'SONIOX_API_KEY'),
          string(credentialsId: 'live-translator-password', variable: 'APP_PASSWORD'),
          string(credentialsId: 'live-translator-azure-speech-key', variable: 'AZURE_SPEECH_KEY')
        ]) {
          sh '''
            mkdir -p "$DEPLOY_DIR" 2>/dev/null || {
              sudo -n mkdir -p "$DEPLOY_DIR"
              sudo -n chown "$(id -un)" "$DEPLOY_DIR"
            }

            # Never touch the saved calls or the runtime files on the server.
            rsync -a --delete \
              --exclude='.git' --exclude='__pycache__' \
              --exclude='calls.db' --exclude='app.pid' --exclude='app.log' --exclude='.env' \
              ./ "$DEPLOY_DIR/"

            cd "$DEPLOY_DIR"

            # Secrets go to .env (readable by the jenkins user only) so Monit can restart the app after a reboot.
            (umask 077 && python3 -c 'import os, shlex
for k in ("OPENAI_API_KEY", "SONIOX_API_KEY", "APP_PASSWORD", "PORT", "PUBLIC_HOST",
          "AZURE_SPEECH_KEY", "AZURE_SPEECH_REGION"):
    print("export %s=%s" % (k, shlex.quote(os.environ[k])))' > .env)

            # JENKINS_NODE_COOKIE stops Jenkins from killing the app when the build ends.
            JENKINS_NODE_COOKIE=dontKillMe ./start.sh

            # Install the Monit check (skipped if monit isn't installed).
            if command -v monit >/dev/null; then
              sudo -n cp monit/translate.conf /etc/monit/conf.d/translate.conf
              sudo -n monit -t && sudo -n monit reload
            fi
          '''
        }
      }
    }

    stage('Smoke test') {
      steps {
        sh '''
          # 401 means the app is up and asking for the password.
          for i in $(seq 1 20); do
            code=$(curl -s -o /dev/null -w '%{http_code}' -H "Host: $PUBLIC_HOST" "http://127.0.0.1:$PORT/" || true)
            if [ "$code" = 401 ]; then echo "app is up"; exit 0; fi
            sleep 1
          done
          echo "app did not come up"; tail -20 "$DEPLOY_DIR/app.log"; exit 1
        '''
      }
    }
  }

  post {
    success { echo "Deployed build #${env.BUILD_NUMBER} to https://${env.PUBLIC_HOST}" }
  }
}
