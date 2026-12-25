# The one place that turns an environment into public names (docs/website-environments.md).
{
  domain,
  sandboxDomain ? "sandbox.${domain}",
}: {
  environment = name: {
    web = "${name}.${domain}";
    cms = "cms.${name}.${domain}";
    identity = "id.${name}.${domain}";
  };
  # One level below sandboxDomain, so one wildcard record and certificate cover every pull request.
  sandbox = pullRequest: {
    web = "pr-${toString pullRequest}.${sandboxDomain}";
    cms = "cms-pr-${toString pullRequest}.${sandboxDomain}";
    identity = "id-pr-${toString pullRequest}.${sandboxDomain}";
  };
}
