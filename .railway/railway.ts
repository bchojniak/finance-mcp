import { defineRailway, github, project, service, volume } from "railway/iac";

export const partial = "finance-mcp";

export default defineRailway(() => {
  const dataVolume = volume("finance-mcp-volume", {
    region: "us-west2",
    sizeMB: 5000,
  });
  const financeMcp = service("finance-mcp", {
    source: github("bchojniak/finance-mcp", { branch: "main", checkSuites: false }),
    build: { buildEnvironment: "V3", builder: "DOCKERFILE", dockerfilePath: "Dockerfile" },
    replicas: { "us-west2": 1 },
    deploy: {
      overlapSeconds: 0,
      restartPolicyType: "ON_FAILURE",
      restartPolicyMaxRetries: 10,
    },
    volumeMounts: { "/data": dataVolume },
  });

  return project("finance-mcp", {
    variables: { managed: false },
    resources: [dataVolume, financeMcp],
  });
});
