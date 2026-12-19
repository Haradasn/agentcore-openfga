# Deploying the interceptor (example)

`sam/template.yaml` is an **example** AWS SAM template. It is not deployed or tested
against AWS by this repository's CI. Review it (network access to OpenFGA, IAM,
logging) before use.

```bash
# from the repository root
sam build -t deploy/sam/template.yaml
sam deploy --guided
```

Then attach the function to your gateway. Field names follow
<https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-interceptors-configuration.html>:

```bash
aws bedrock-agentcore-control create-gateway \
  --name my-gateway \
  --role-arn arn:aws:iam::123456789012:role/my-gateway-service-role \
  --protocol-type MCP \
  --authorizer-type CUSTOM_JWT \
  --authorizer-configuration '{"customJWTAuthorizer": {"discoveryUrl": "https://.../.well-known/openid-configuration", "allowedClients": ["<client-id>"]}}' \
  --interceptor-configurations '[{
    "interceptor": {"lambda": {"arn": "<InterceptorFunctionArn>"}},
    "interceptionPoints": ["REQUEST", "RESPONSE"],
    "inputConfiguration": {"passRequestHeaders": true}
  }]'
```

The gateway service role must be allowed to call `lambda:InvokeFunction` on the
interceptor function (and only that function).

For an existing gateway use the UpdateGateway API with the same
`interceptorConfigurations` structure.
