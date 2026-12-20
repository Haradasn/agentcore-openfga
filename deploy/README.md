# Deploying the interceptor (example)

`sam/template.yaml` is an **example** AWS SAM template. It was deployed once by hand
(inside a VPC, 2026-12-20) through the live test below; CI does not deploy it. Review it (network access to OpenFGA, IAM,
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

## Live test (disposable)

`live-test/` creates a complete throwaway environment: AgentCore Gateway, Cognito user
pool, dummy tools, and an in-memory OpenFGA on a `t4g.micro` that only the interceptor
can reach. It needs the AWS CLI, `uv`, an S3 bucket for artifacts and a **non-production**
account. The EC2 instance and its public IP are billed until you delete the stack.

```bash
deploy/live-test/deploy.sh <artifact-bucket>
python3 deploy/live-test/live_test.py setup    # test users, OpenFGA store, interceptor config
python3 deploy/live-test/live_test.py test     # allow/deny matrix
python3 deploy/live-test/live_test.py outage   # freezes OpenFGA; calls must still be denied
aws cloudformation delete-stack --stack-name agentcore-openfga-live
```

Before deleting the stack you can let a real agent use the gateway:

```bash
python3 deploy/live-test/agent_demo.py         # headless Claude Code, uses your Claude plan
```

It asks the same agent for documents as two different users, gives it a support case with
planted instructions (refund, rewrite the policy, read a confidential document), and grants
and revokes a permission between questions. What the model does can vary between runs; what
the gateway lets through does not depend on the model.

Deleting the stack leaves the artifact bucket and the Lambda log groups behind.
