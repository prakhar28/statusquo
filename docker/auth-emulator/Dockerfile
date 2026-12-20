# Firebase Auth emulator only (no Java needed: the Auth emulator is pure Node).
FROM node:22-slim
RUN npm install -g firebase-tools@16.0.1 && npm cache clean --force
WORKDIR /emulator
COPY firebase.json .
ENV FIREBASE_CLI_DISABLE_UPDATE_CHECK=true
EXPOSE 9099
HEALTHCHECK --interval=3s --timeout=3s --retries=40 \
  CMD node -e "fetch('http://127.0.0.1:9099/').then(r=>process.exit(r.ok?0:1)).catch(()=>process.exit(1))"
# demo- project id: the emulator never contacts a real Google project.
CMD ["firebase", "emulators:start", "--only", "auth", "--project", "demo-statusquo"]
