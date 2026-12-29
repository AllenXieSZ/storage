# AgentCore Runtime + Amazon EFS Access Point：按用户隔离与持久化实测

测试日期：2026-12-29　Region：us-east-2（Ohio）　Runtime：microVM，Platform V2，VPC 模式

本文测试的场景是：每个 Agent（AgentCore Runtime）只能挂载属于自己的 EFS access point；Runtime 会话停止后，新 Runtime 按 tag 找到同一个 access point 挂载，数据仍然存在。文中给出全部命令和脚本，读者可以按步骤复现。

> ### ⚠️ 先看这里：按 session 隔离的方案（第七节）及其弊端
> 本文第一～六节实现的是**一个 Runtime 对应一个 access point**。如果业务需要**一个 session 对应一个 access point**（tag `sessionid=<runtimeSessionId>`），请看文末[第七节](#七按-session-隔离每个-session-一个-access-point容器内自挂载)：
> - Runtime 原生的 `efsAccessPoint` 配置**做不到**：ARN 是固定值，不支持 `{runtimeSessionId}` 变量（只有 `s3BucketMount.prefix` 支持）。
> - 可行做法是**容器内自挂载**：容器镜像以 root 运行，每个 session 首次调用时找到自己的 access point，执行 `mount -t efs`。已实测成功。**按 tag 调 EFS API 查找在规模上会被 EFS 控制面 API 限流**（2,500 个 session 只成功 124～1,713 个）。改为 **DynamoDB 映射表（sid→fsap，IAM `dynamodb:LeadingKeys`=session ID）** 后，2,500 个同时在线的 session 全部成功，查找到可写入 p50 0.71 s，见 7.6。
> - **主要弊端（已实测）**：
>   1. **IAM 隔离不完整**。session 级 IAM 键 `aws:AgentCoreRuntimeSourceSid` 只能限制**查询**（`DescribeAccessPoints` 按 `aws:ResourceTag/sessionid`）。`ClientMount/ClientWrite` 只作用在 file-system 资源上，不能按 access point 的 tag 判断。**session B 只要拿到 A 的 fsap-id，就能挂载并读到 A 的数据。**
>   2. 必须改为**容器镜像 + root 运行 + VPC 模式**，不能再用代码 zip 部署。access point 的创建和清理要由后端自己管理。
>   3. 每个文件系统最多 **10,000 个 access point**（EFS 配额）；同时在线的 session 受 AgentCore Active session workloads 配额限制（us-east-2 默认 2,500，可调）；access point 创建约 1 个/s，必须预先创建。容器里没有 systemd，`amazon-efs-mount-watchdog` 起不来，TLS 隧道没有守护进程自动重连。
> - **需要 IAM 强制隔离时**：用 `s3BucketMount` 加 `prefix: sessions/{runtimeSessionId}/`，或用 Session storage（Preview）。

---

## 一、理论

### 1. AgentCore Runtime 的文件系统配置

AgentCore Runtime 通过 `filesystemConfigurations` 参数挂载持久化存储，分两类（[File system configurations for AgentCore Runtime][fs]）：

| 类别 | 类型 | 隔离 | 持久性 | 说明 |
|---|---|---|---|---|
| 托管 | Session storage（Preview） | 每会话隔离 | stop/resume 后保留，空闲 14 天清空 | 无需 VPC |
| 托管 | Capacity provider volume | 每会话隔离 | 卷保留 | 仅 Instances 类型 Runtime |
| 自带（BYO） | **Amazon EFS access point** | **跨会话、跨 Agent 共享** | **客户自己管理，删除 Runtime 不影响数据** | VPC 模式，或 V2 的 PUBLIC 模式 |
| 自带（BYO） | Amazon S3 Files access point | 共享 | 客户管理 | 同上 |
| 自带（BYO） | S3 bucket mount | 可按 `{runtimeSessionId}` 前缀隔离 | 客户管理 | 仅 V2 |

EFS 属于"自带文件系统"，文档原文的关键点：

- AgentCore 在每次以**新的 session ID 调用**时启动 microVM，在 microVM 里通过同 AZ 的挂载目标，用 **NFSv4.1 over TLS（2049 端口）** 挂载 access point。镜像里不需要装 `amazon-efs-utils`，也不需要写挂载代码（[Amazon EFS mount flow][fs-efs-flow]）。
- 执行角色带有 `elasticfilesystem:ClientMount` 且有 `AccessPointArn` 条件时，挂载走 IAM 认证（[How AgentCore mounts file systems][fs-how]）。
- 通过 access point 的所有文件操作都**以 access point 上配置的 POSIX UID/GID 执行**，这个身份应与容器进程用户一致（[Bring-your-own file systems][fs-byo]）。
- 挂载路径必须是 `/mnt/` 下的一级子目录（如 `/mnt/efs`）。每个 Runtime 最多配置 2 个 EFS access point，总共最多 5 个文件系统配置（[Limits][fs-limits]）。
- 挂载点只在**调用（invoke）时**可用，初始化阶段不可用（[Invoke and use persistent storage][fs-invoke]）。
- 每个挂载有 30 秒超时，挂载失败时 `InvokeAgentRuntime` 返回 424（[Troubleshoot][fs-trouble]）。
- 生命周期：Runtime 版本更新不影响数据；删除 Runtime 只卸载文件系统，数据保留在客户账号里（[Lifecycle behavior][fs-lifecycle]）。

### 2. 为什么用 access point 做按用户隔离

EFS access point 提供两层隔离：

1. **目录隔离**：access point 的 `RootDirectory`（如 `/user1`）会成为挂载方看到的 `/`，挂载方看不到上级目录和其他用户的目录。
2. **身份强制**：`PosixUser` 会覆盖客户端的 UID/GID，容器里的进程是什么用户都不影响。

挂载权限有两道 IAM 控制，都基于条件键 `elasticfilesystem:AccessPointArn`：

| 控制点 | 写在哪里 | 作用 | 单独使用的局限 |
|---|---|---|---|
| 执行角色 identity policy | IAM 角色 | 角色 N 只能挂 access point N（文档推荐写法） | 只约束这个角色。**其他**拥有宽泛 EFS 权限的角色仍然可以挂 access point N |
| 文件系统策略 resource policy | EFS | access point N 只允许 PrincipalArn = 角色 N（显式 Deny） | 对所有主体生效，显式 Deny 不能被任何 Allow 覆盖 |

本测试两道都配，并用反向测试验证：只靠角色策略**不足以**保证"access point 1 只有 enduser1 能挂"，必须同时配文件系统策略。

### 3. 网络（VPC 模式）

按 [VPC 文档][vpc-sg] 的要求：

- Runtime 的安全组需要出站 TCP 2049 到挂载目标安全组；挂载目标安全组需要入站 TCP 2049，来源为 Runtime 安全组。
- Runtime 的子网和 EFS 挂载目标至少要有一个共同 AZ（[Subnet and Availability Zone selection][fs-az]）。us-east-2 支持的 AZ 是 use2-az1/az2/az3（[Supported AZs][vpc-az]）。
- VPC 需开启 DNS hostnames 和 DNS resolution。挂载时解析的主机名是 `<az-id>.<fs-id>.efs.<region>.amazonaws.com`。
- 子网需要通过 NAT 出网（拉取代码、写日志）。

---

## 二、测试架构

```
                     EFS fs-xxx (Provisioned 400 MiB/s, encrypted)
                    /user1   /user2   /user3   /user4   /user5
                       |        |        |        |        |
   access point  ->  AP1      AP2      AP3      AP4      AP5     (POSIX 1000:1000, tag owner=runtime-enduserN)
                       |        |        |        |        |
   IAM 角色      ->  role1    role2    role3    role4    role5   (ClientMount/Write 仅限自己的 AP)
                       |        |        |        |        |
   Runtime       ->  enduser1 enduser2 enduser3 enduser4 enduser5   (/mnt/efs)
                                          |
                               stop-runtime-session
                                          |
                             enduser3_new（按 tag 找到 AP3 并挂载，校验文件）
```

---

## 三、复现步骤

### 0. 前提与变量

- 一个 VPC，至少两个**私有子网（走 NAT）**，且在 AgentCore 支持的 AZ 内，VPC 开启 DNS。
- 一个 S3 桶存放 Agent 代码 zip（同 Region）。
- AWS CLI v2（需要包含 `bedrock-agentcore-control` 的 `--filesystem-configurations` 参数），Python boto3 ≥ 1.44。

```bash
export AWS_REGION=us-east-2
export ACCT=$(aws sts get-caller-identity --query Account --output text)
export VPC_ID=vpc-xxxxxxxx
export SUBNET_IDS=subnet-aaaa,subnet-cccc        # 私有子网，例：us-east-2a(use2-az1) + us-east-2c(use2-az3)
export CODE_BUCKET=my-agentcore-code-bucket
SUBNET_A=${SUBNET_IDS%,*}; SUBNET_C=${SUBNET_IDS#*,}

# 确认子网所在 AZ ID（必须在 AgentCore 支持列表里）
aws ec2 describe-subnets --subnet-ids $SUBNET_A $SUBNET_C \
  --query 'Subnets[*].[SubnetId,AvailabilityZoneId]' --output table
```

### 步骤 1：创建 Provisioned 400 MiB/s 的 EFS

```bash
FS_ID=$(aws efs create-file-system \
  --creation-token agentcore-ap-iso-$(date +%s) \
  --performance-mode generalPurpose \
  --throughput-mode provisioned --provisioned-throughput-in-mibps 400 \
  --encrypted \
  --tags Key=Name,Value=agentcore-ap-isolation \
  --query FileSystemId --output text)

aws efs describe-file-systems --file-system-id $FS_ID \
  --query 'FileSystems[0].[LifeCycleState,ThroughputMode,ProvisionedThroughputInMibps]'
```

安全组（Runtime 一个，挂载目标一个，规则来自 [VPC 文档][vpc-sg]）：

```bash
SG_RT=$(aws ec2 create-security-group --group-name agentcore-ap-iso-runtime \
  --description "AgentCore runtime ENI" --vpc-id $VPC_ID --query GroupId --output text)
SG_MT=$(aws ec2 create-security-group --group-name agentcore-ap-iso-efs-mt \
  --description "EFS mount target" --vpc-id $VPC_ID --query GroupId --output text)
# 挂载目标：只允许来自 Runtime SG 的 2049
aws ec2 authorize-security-group-ingress --group-id $SG_MT \
  --ip-permissions "IpProtocol=tcp,FromPort=2049,ToPort=2049,UserIdGroupPairs=[{GroupId=$SG_RT}]"
# Runtime SG 默认出站全放通；如果收紧了出站规则，需要单独放行到 $SG_MT 的 2049
```

在 Runtime 使用的每个子网 AZ 建挂载目标：

```bash
for s in $SUBNET_A $SUBNET_C; do
  aws efs create-mount-target --file-system-id $FS_ID --subnet-id $s --security-groups $SG_MT
done
aws efs describe-mount-targets --file-system-id $FS_ID \
  --query 'MountTargets[*].[MountTargetId,AvailabilityZoneId,LifeCycleState]' --output table
```

实测结果：

```
STEP1 EFS fs-08a3aeab2828b2d81 mode=provisioned provisioned=400.0MiB/s
STEP1 mount targets: fsmt-04fd2387775031110@us-east-2a(use2-az1), fsmt-0e29f4d6df6713e57@us-east-2c(use2-az3)
```

挂载目标从创建到 `available` 约 1.5 分钟。

### 步骤 2：创建 5 个 access point（user1～user5 子目录）

POSIX 身份用 1000:1000。目录由 EFS 在第一次挂载时按 `CreationInfo` 自动创建，权限 750，只有属主可以进入。

```bash
for i in 1 2 3 4 5; do
  aws efs create-access-point --file-system-id $FS_ID \
    --posix-user Uid=1000,Gid=1000 \
    --root-directory "Path=/user$i,CreationInfo={OwnerUid=1000,OwnerGid=1000,Permissions=750}" \
    --tags Key=Name,Value=ap-user$i \
    --query AccessPointArn --output text
done
# 记下 5 个 ARN
AP1=arn:aws:elasticfilesystem:$AWS_REGION:$ACCT:access-point/fsap-...   # 依次 AP2..AP5
```

实测：

| user | access point | 根目录 |
|---|---|---|
| user1 | fsap-0b0c80d8eefcebe3b | /user1 |
| user2 | fsap-03e9a1c7c8f929f3e | /user2 |
| user3 | fsap-05181c9b7858caa9a | /user3 |
| user4 | fsap-0f161b5f8dcf001d4 | /user4 |
| user5 | fsap-08eba2b2202ec4f11 | /user5 |

### 步骤 3：IAM 授权和 5 个 Runtime

#### 3.1 每个 Runtime 一个执行角色

信任策略（只允许本账号本 Region 的 AgentCore 扮演）：

```bash
cat > trust.json <<EOF
{"Version":"2012-10-17","Statement":[{"Effect":"Allow",
  "Principal":{"Service":"bedrock-agentcore.amazonaws.com"},"Action":"sts:AssumeRole",
  "Condition":{"StringEquals":{"aws:SourceAccount":"$ACCT"},
               "ArnLike":{"aws:SourceArn":"arn:aws:bedrock-agentcore:$AWS_REGION:$ACCT:*"}}}]}
EOF
```

权限策略以文档 [IAM permissions for EFS][fs-iam] 为基础，**另外补了 `DescribeMountTargets`**：

```bash
FS_ARN=arn:aws:elasticfilesystem:$AWS_REGION:$ACCT:file-system/$FS_ID
make_policy () {   # $1 = 本角色允许的 AP ARN
cat <<EOF
{"Version":"2012-10-17","Statement":[
 {"Sid":"DescribeOwnAP","Effect":"Allow","Action":"elasticfilesystem:DescribeAccessPoints","Resource":["$FS_ARN","$1"]},
 {"Sid":"DescribeMountTargets","Effect":"Allow","Action":"elasticfilesystem:DescribeMountTargets","Resource":"$FS_ARN"},
 {"Sid":"MountOnlyOwnAP","Effect":"Allow","Action":["elasticfilesystem:ClientMount","elasticfilesystem:ClientWrite"],
  "Resource":"$FS_ARN","Condition":{"ArnEquals":{"elasticfilesystem:AccessPointArn":"$1"}}},
 {"Sid":"Logs","Effect":"Allow","Action":["logs:CreateLogGroup","logs:CreateLogStream","logs:PutLogEvents","logs:DescribeLogStreams","logs:DescribeLogGroups"],"Resource":"*"},
 {"Sid":"Code","Effect":"Allow","Action":"s3:GetObject","Resource":"arn:aws:s3:::$CODE_BUCKET/efs_ap_isolation/*"}]}
EOF
}
for i in 1 2 3 4 5; do
  AP=$(eval echo \$AP$i)
  aws iam create-role --role-name agentcore-ap-iso-enduser$i-role --assume-role-policy-document file://trust.json
  aws iam put-role-policy --role-name agentcore-ap-iso-enduser$i-role --policy-name efs-own-ap-only \
    --policy-document "$(make_policy $AP)"
done
```

> ⚠️ **实测与文档不一致**：文档的示例策略只有 `DescribeAccessPoints` + `ClientMount` + `ClientWrite`。按示例配置时，`CreateAgentRuntime` 直接失败：
> `ValidationException: Execution role is missing required filesystem permissions. Ensure the role has elasticfilesystem:DescribeMountTargets`
> 补上 `DescribeMountTargets` 后才能创建成功。

#### 3.2 文件系统策略：access point N 只允许角色 N

```bash
ROLE_ARN () { echo arn:aws:iam::$ACCT:role/agentcore-ap-iso-enduser$1-role; }
CLIENT='["elasticfilesystem:ClientMount","elasticfilesystem:ClientWrite","elasticfilesystem:ClientRootAccess"]'
STMTS=""
for i in 1 2 3 4 5; do
  AP=$(eval echo \$AP$i)
  STMTS="$STMTS{\"Sid\":\"OnlyEnduser${i}OnAP${i}\",\"Effect\":\"Deny\",\"Principal\":{\"AWS\":\"*\"},\"Action\":$CLIENT,
   \"Resource\":\"$FS_ARN\",\"Condition\":{\"ArnEquals\":{\"elasticfilesystem:AccessPointArn\":\"$AP\"},
   \"ArnNotEquals\":{\"aws:PrincipalArn\":\"$(ROLE_ARN $i)\"}}},"
done
cat > fs-policy.json <<EOF
{"Version":"2012-10-17","Statement":[ $STMTS
 {"Sid":"DenyMountWithoutAccessPoint","Effect":"Deny","Principal":{"AWS":"*"},"Action":$CLIENT,
  "Resource":"$FS_ARN","Condition":{"Null":{"elasticfilesystem:AccessPointArn":"true"}}},
 {"Sid":"DenyNonTLS","Effect":"Deny","Principal":{"AWS":"*"},"Action":"*",
  "Resource":"$FS_ARN","Condition":{"Bool":{"aws:SecureTransport":"false"}}}]}
EOF
aws efs put-file-system-policy --file-system-id $FS_ID --policy file://fs-policy.json
```

这份策略有三条规则：
- 访问 AP N 的主体只要不是角色 N 就拒绝；
- 不经过 access point 直接挂根目录的拒绝；
- 非 TLS 连接拒绝。

策略里只有 Deny，没有 Allow。同账号的主体，挂载权限来自各自的 IAM identity policy。

#### 3.3 Agent 代码

[`agent_main.py`](./agent_main.py) 是最小的 HTTP 服务（监听 0.0.0.0:8080，`GET /ping` 健康检查，`POST /invocations`），支持三个 action：
- `info`：列出 `/mnt/efs` 下的文件及 sha256；
- `write`：写 N 个 1 MiB 文件，文件名形如 `<RUNTIME_NAME>_fileXX.bin`，每个文件都 fsync；
- `probe`：在挂载点写 1 字节并 fsync，返回耗时。

```bash
mkdir pkg && cp agent_main.py pkg/main.py && touch pkg/requirements.txt
(cd pkg && zip -q ../deployment.zip main.py requirements.txt)
aws s3 cp deployment.zip s3://$CODE_BUCKET/efs_ap_isolation/deployment.zip
```

#### 3.4 创建 5 个 Runtime，各自挂载自己的 access point

命令格式来自文档 [Configure an Amazon EFS access point][fs-cfg-efs]：

```bash
for i in 1 2 3 4 5; do
  AP=$(eval echo \$AP$i)
  aws bedrock-agentcore-control create-agent-runtime \
    --agent-runtime-name enduser$i \
    --role-arn $(ROLE_ARN $i) \
    --platform-version V2 \
    --agent-runtime-artifact "{\"codeConfiguration\":{\"code\":{\"s3\":{\"bucket\":\"$CODE_BUCKET\",\"prefix\":\"efs_ap_isolation/deployment.zip\"}},\"runtime\":\"PYTHON_3_12\",\"entryPoint\":[\"main.py\"]}}" \
    --network-configuration "{\"networkMode\":\"VPC\",\"networkModeConfig\":{\"subnets\":[\"$SUBNET_A\",\"$SUBNET_C\"],\"securityGroups\":[\"$SG_RT\"]}}" \
    --filesystem-configurations "[{\"efsAccessPoint\":{\"accessPointArn\":\"$AP\",\"mountPath\":\"/mnt/efs\"}}]" \
    --environment-variables RUNTIME_NAME=enduser$i \
    --lifecycle-configuration idleRuntimeSessionTimeout=900,maxLifetime=3600 \
    --query '[agentRuntimeId,agentRuntimeArn]' --output text
done
# 等待 READY
aws bedrock-agentcore-control get-agent-runtime --agent-runtime-id <id> --query status
```

实测：5 个 Runtime 并行创建，从调用 API（08:07:16～20）到全部 READY（08:16:17）约 **9 分钟**。

### 步骤 4：给 access point 打 tag，各 Runtime 写 10 个 1 MiB 文件

```bash
for i in 1 2 3 4 5; do
  AP=$(eval echo \$AP$i)
  aws efs tag-resource --resource-id ${AP##*/} --tags Key=owner,Value=runtime-enduser$i
done

# session id 至少 33 个字符
SID=enduser1-session-$(uuidgen)
aws bedrock-agentcore invoke-agent-runtime \
  --agent-runtime-arn <enduser1 arn> --runtime-session-id $SID \
  --content-type application/json --accept application/json \
  --payload '{"action":"write","count":10}' --cli-binary-format raw-in-base64-out out.json
cat out.json
```

实测（每个 Runtime 的首次调用，也就是冷启动 microVM + 挂载 EFS + 写 10 MiB 并 fsync）：

| Runtime | 调用耗时 | 进程身份 | 看到的文件 |
|---|---|---|---|
| enduser1 | 13.45 s | uid=991(agentcore-runtime-user) | enduser1_file01～10.bin，各 1,048,576 B |
| enduser2 | 8.86 s | 同上 | 只有 enduser2_file01～10.bin |
| enduser3 | 8.13 s | 同上 | 只有 enduser3_file01～10.bin |
| enduser4 | 10.48 s | 同上 | 只有 enduser4_file01～10.bin |
| enduser5 | 7.99 s | 同上 | 只有 enduser5_file01～10.bin |

- 每个 Runtime 只能看到自己目录下的 10 个文件，看不到其他用户的。
- 容器进程是 uid 991，文件属主是 access point 强制的 1000，说明 POSIX 身份强制生效了。

microVM 里看到的挂载如下。端口在 20000+ 之间变化，客户端地址是 `127.0.0.1`，推测（未实测）是 microVM 内部的 TLS 代理（类似 efs-utils 的 stunnel）在本机监听，再转发到挂载目标：

```
127.0.0.1:/ on /mnt/efs type nfs4 (rw,relatime,vers=4.1,rsize=1048576,wsize=1048576,namlen=255,hard,noresvport,proto=tcp,port=21012,timeo=600,retrans=2,sec=sys,clientaddr=127.0.0.1,local_lock=none,addr=127.0.0.1)
```

### 步骤 5：停止 enduser3，新 Runtime 按 tag 找到 access point 挂载并校验

AgentCore **没有**"停止 Runtime"的 API。可以停的是会话（`StopRuntimeSession`），停止后 microVM 被回收，Runtime 定义本身仍然存在。

```bash
# 1) 停止 enduser3 的会话（就是步骤 4 写文件时用的 session id）
aws bedrock-agentcore stop-runtime-session \
  --agent-runtime-arn <enduser3 arn> --runtime-session-id $SID3

# 2) 按 tag 查找 access point
aws resourcegroupstaggingapi get-resources \
  --tag-filters Key=owner,Values=runtime-enduser3 \
  --resource-type-filters elasticfilesystem:access-point \
  --query 'ResourceTagMappingList[].ResourceARN' --output text

# 3) 用 enduser3 的角色新建 Runtime，挂载查到的 AP（其余参数同 3.4）
aws bedrock-agentcore-control create-agent-runtime --agent-runtime-name enduser3_new \
  --role-arn $(ROLE_ARN 3) ... \
  --filesystem-configurations "[{\"efsAccessPoint\":{\"accessPointArn\":\"<查到的 ARN>\",\"mountPath\":\"/mnt/efs\"}}]"

# 4) READY 后用新 session 调用 info
aws bedrock-agentcore invoke-agent-runtime --agent-runtime-arn <enduser3_new arn> \
  --runtime-session-id enduser3-new-session-$(uuidgen) --payload '{"action":"info"}' \
  --content-type application/json --accept application/json --cli-binary-format raw-in-base64-out out.json
```

实测：

```
STEP5 stop-runtime-session enduser3 -> HTTP 200
STEP5 lookup owner=runtime-enduser3 -> ['arn:aws:elasticfilesystem:us-east-2:<acct>:access-point/fsap-05181c9b7858caa9a']
STEP5 enduser3_new sees 10 files: enduser3_file01.bin … enduser3_file10.bin  sizes={1048576}
sha256 (new): dd6cedeb…5482b6 enduser3_file01.bin / 2e5e12f1…badaf7a file02 / b83d8341…b206ea file03
sha256 (old): dd6cedeb…5482b6 enduser3_file01.bin / 2e5e12f1…badaf7a file02 / b83d8341…b206ea file03
```

**结论：enduser3 写入的 10 个文件全部还在，抽查的 sha256 与写入时一致。** 数据在客户的 EFS 里，与 Runtime 和会话的生命周期无关，符合文档"customer-managed, data persists"的描述。

### 步骤 6（反向测试）：其他角色能否挂载 access point 1？

| 用例 | 配置 | 结果 |
|---|---|---|
| A | 用 **enduser2 的角色** 创建挂载 AP1 的 Runtime | `CreateAgentRuntime` 直接被拒（ValidationException：缺 `DescribeAccessPoints`，因为角色 2 只能查看 AP2），Runtime 根本建不出来 |
| B | 新建一个 EFS 权限宽泛的角色（`Describe*`、`ClientMount`、`ClientWrite`，Resource `*`，**没有** AccessPointArn 条件），用它创建挂载 AP1 的 Runtime | Runtime 能创建，也能 READY；**invoke 时返回 `EFS mount failed: access denied`**（耗时 41.7 s），被文件系统策略的显式 Deny 拦截 |

用例 B 说明：如果只配执行角色策略（文档示例），**任何**另一个拥有宽泛 EFS 权限的角色都能挂上 AP1。要真正做到"AP1 只有 enduser1 能挂"，必须在 EFS 文件系统策略里按 `aws:PrincipalArn` 显式 Deny。

---

## 四、挂载 access point 到可写入需要多少秒

> ⚠️ **更正（2026-12-29 复测）**：下表的"≈4.7 s"**不能当作挂载开销**。复测中，挂载同一类 EFS 的 enduser1/enduser4，冷启动中位数只有 2.5 s，和不挂文件系统的 Runtime 一样（2.7 s）。另外新建 4 个只差一个变量的 Runtime 连续测 100 分钟，结果是：新建的 Runtime 不论挂不挂 EFS，冷启动都比老 Runtime 慢（挂 EFS 4～6.5 s，不挂 3.6～4 s，老 Runtime 2.4～2.9 s），差异来自 Runtime 本身的状态，原因还在排查。**能确定的挂载耗时见第七节：容器内 `mount -t efs`（TLS+IAM）实测 0.5～1.2 s，从按 tag 查找到可写入共 0.7～1.4 s。**

AgentCore 的挂载发生在 microVM 内部，客户代码看不到挂载开始的时刻。所以本测试用**对照组相减**来估算：在同一 VPC、子网、安全组、角色、代码下，建两个 Runtime，一个挂 EFS access point（`mountprobe_efs`），一个不挂任何文件系统（`mountprobe_nofs`）。每个 Runtime 用 5 个新 session 各做一次冷调用，调用后立即 stop session，下一轮仍然是冷启动。脚本见 [`probe.py`](./probe.py)。

| 指标（5 次） | 挂 EFS AP | 不挂文件系统 | 差值 |
|---|---|---|---|
| 新 session 首次 invoke（冷启动 microVM），中位数 | **7.37 s**（6.32～9.17） | **2.69 s**（2.57～2.78） | **≈ 4.7 s** |
| 同一 session 第二次 invoke（热），中位数 | 0.36 s | 0.32 s | ≈ 0 |
| 首次在 `/mnt/efs` 写 1 字节 + fsync | 14.9～18.1 ms | — | — |

结论：

- **挂载 EFS access point 让每个新 session 的首次调用多出约 4.7 秒（中位数，逐对相减范围 3.7～6.5 s）。** 这是由对照组相减推算出来的，AgentCore 没有单独给出挂载耗时的指标。挂载在调用到达代码之前完成：代码第一次被调用时，`/mnt/efs` 已经可以直接写入，第一次写入加 fsync 只需 15～18 ms。
- 同一 session 后续调用不再挂载，开销与不挂文件系统时相同。
- 步骤 4 里首次调用 8～13 s，包括冷启动、挂载和写 10 MiB 并逐个 fsync，与上表一致。
- 文档规定的单个挂载超时是 30 s，实测约 4.7 s，余量较大。挂载被拒绝时（步骤 6 用例 B），调用 41.7 s 后才返回 424 错误。
- 推测（未实测）：probe 里 5 个 session 的 `/proc/uptime` 都约 131 s，进程启动时间都是开机后 37.93 s，几乎完全相同。说明 microVM 很可能是从预先准备好的快照恢复的，不是每次从零启动，所以冷启动只有 2.7 s。挂载 EFS 则发生在恢复之后，增加了约 4.7 s。

---

## 五、要点总结

1. EFS access point 加上 AgentCore 的 `filesystemConfigurations.efsAccessPoint`，不需要写任何挂载代码，也不需要特权容器，就能实现"每用户一个目录 + 强制 POSIX 身份"。
2. **按用户隔离必须两层都配**：执行角色策略（文档推荐的 `AccessPointArn` 条件）加上 EFS 文件系统策略（按 `aws:PrincipalArn` 显式 Deny）。只配第一层时，权限宽泛的其他角色仍然能挂载。
3. **执行角色需要额外的 `elasticfilesystem:DescribeMountTargets`**，文档示例策略里没有写，缺少时无法创建 Runtime。
4. 数据持久性由 EFS 保证：会话停止、新建 Runtime 或删除 Runtime 都不影响数据。通过 tag（如 `owner=runtime-enduserN`）可以把用户和 access point 关联起来，新 Runtime 按 tag 找到原来的 access point 继续使用。
5. 性能影响：第四节的 4.7 s 已更正，挂载本身约 1 s（见第七节），之后的 I/O 就是普通 EFS 的 NFS 延迟（首次写入加 fsync 约 15 ms）。对时延敏感的场景，应复用 session，避免每次请求都开新 session。

---

## 六、清理

```bash
# Runtime
for id in $(aws bedrock-agentcore-control list-agent-runtimes --query 'agentRuntimes[?starts_with(agentRuntimeName,`enduser`)||starts_with(agentRuntimeName,`mountprobe`)].agentRuntimeId' --output text); do
  aws bedrock-agentcore-control delete-agent-runtime --agent-runtime-id $id; done
# 等 Runtime 删完（ENI 释放）后再删 EFS
for ap in $(aws efs describe-access-points --file-system-id $FS_ID --query 'AccessPoints[].AccessPointId' --output text); do aws efs delete-access-point --access-point-id $ap; done
for mt in $(aws efs describe-mount-targets --file-system-id $FS_ID --query 'MountTargets[].MountTargetId' --output text); do aws efs delete-mount-target --mount-target-id $mt; done
aws efs delete-file-system --file-system-id $FS_ID          # 挂载目标删除完成后
aws ec2 delete-security-group --group-id $SG_MT; aws ec2 delete-security-group --group-id $SG_RT
for i in 1 2 3 4 5; do aws iam delete-role-policy --role-name agentcore-ap-iso-enduser$i-role --policy-name efs-own-ap-only; aws iam delete-role --role-name agentcore-ap-iso-enduser$i-role; done
```

注意：Provisioned 吞吐按预置值计费，与实际用量无关，测完请及时删除。

---

## 七、按 session 隔离：每个 session 一个 access point（容器内自挂载）

### 7.1 为什么原生配置做不到
- `create-agent-runtime` 的 `efsAccessPoint.accessPointArn` 必须是固定 ARN（CLI 约束 `arn:aws[-a-z]*:elasticfilesystem:...:access-point/fsap-[0-9a-f]{8,40}`），不能写变量。
- 只有 `s3BucketMount.prefix` 支持 `{runtimeSessionId}` 占位符，session 启动时替换（[Give each session its own prefix][fs-s3-per-session]）。
- 文档对 BYO EFS 的定位是"跨 session、跨 Agent 共享"（[Lifecycle behavior][fs-lifecycle]）。

### 7.2 方案：容器内自挂载 + 按 tag 查找
依据文档 [Mount your own file systems in your container – NFS][fuse-nfs]（仅 V2），有三项要求：容器以 `USER 0` 运行；VPC 模式能连到挂载目标 2049 端口；执行角色有挂载权限。

流程：
1. 后端为每个 session 创建 access point，根目录 `/sessions/<sid>`，tag `sessionid=<sid>`。
2. 后端用这个 `<sid>` 调用 `InvokeAgentRuntime`。
3. Agent 首次调用时，从请求头 `X-Amzn-Bedrock-AgentCore-Runtime-Session-Id`（[runtime-sessions][sessions]）拿到 sid，按 tag 查到 access point，执行
   `mount -t efs -o tls,iam,region=us-east-2,accesspoint=<fsap> <fs-id>:/ /mnt/efs`。
4. 同一 session 后续调用复用挂载。session 停止后用同一个 sid 再调用，会是新的 microVM，重新查找、重新挂载。

代码：[`per-session/Dockerfile`](./per-session/Dockerfile)、[`per-session/agent.py`](./per-session/agent.py)、[`per-session/run.py`](./per-session/run.py)。

```dockerfile
FROM public.ecr.aws/amazonlinux/amazonlinux:2023
RUN dnf install -y amazon-efs-utils nfs-utils python3 python3-pip && pip3 install boto3 && dnf clean all
COPY agent.py /app/agent.py
USER 0
EXPOSE 8080
CMD ["python3", "/app/agent.py"]
```

```bash
# AgentCore microVM 是 arm64
docker build --platform linux/arm64 -t $ACCT.dkr.ecr.$AWS_REGION.amazonaws.com/agentcore-efs-per-session:v1 per-session/
docker push $ACCT.dkr.ecr.$AWS_REGION.amazonaws.com/agentcore-efs-per-session:v1

aws bedrock-agentcore-control create-agent-runtime --agent-runtime-name ps_efs_selfmount \
  --role-arn arn:aws:iam::$ACCT:role/agentcore-ps-efs-role --platform-version V2 \
  --agent-runtime-artifact "{\"containerConfiguration\":{\"containerUri\":\"$ACCT.dkr.ecr.$AWS_REGION.amazonaws.com/agentcore-efs-per-session:v1\"}}" \
  --network-configuration "{\"networkMode\":\"VPC\",\"networkModeConfig\":{\"subnets\":[\"$SUBNET_A\",\"$SUBNET_C\"],\"securityGroups\":[\"$SG_RT\"]}}" \
  --environment-variables EFS_FS_ID=$FS_ID,AWS_REGION=$AWS_REGION

# 每个 session：先建 AP + tag，再 invoke
SID=sessA-$(uuidgen)
aws efs create-access-point --file-system-id $FS_ID --posix-user Uid=1000,Gid=1000 \
  --root-directory "Path=/sessions/$SID,CreationInfo={OwnerUid=1000,OwnerGid=1000,Permissions=750}" \
  --tags Key=sessionid,Value=$SID
aws bedrock-agentcore invoke-agent-runtime --agent-runtime-arn <arn> --runtime-session-id $SID \
  --payload '{"action":"write","count":10}' --content-type application/json --accept application/json \
  --cli-binary-format raw-in-base64-out out.json
```

### 7.3 执行角色：一个共用角色，用 session 键限制查询
V2 平台会给每个 session 的凭证带上 `aws:AgentCoreRuntimeSourceSid`，值就是 runtimeSessionId（[Session context keys][sessions-keys]）。按文档要求，SDK 客户端要在 handler 里用 `boto3.Session()` 新建，否则拿到的是快照前的凭证，不带这个键。

```json
{"Version":"2012-10-17","Statement":[
 {"Sid":"DescribeOnlyOwnSessionAP","Effect":"Allow","Action":"elasticfilesystem:DescribeAccessPoints",
  "Resource":"arn:aws:elasticfilesystem:<region>:<acct>:access-point/*",
  "Condition":{"StringEquals":{"aws:ResourceTag/sessionid":"${aws:AgentCoreRuntimeSourceSid}"}}},
 {"Sid":"FindByTag","Effect":"Allow","Action":"tag:GetResources","Resource":"*"},
 {"Sid":"MountTargets","Effect":"Allow","Action":["elasticfilesystem:DescribeMountTargets","elasticfilesystem:DescribeFileSystems"],"Resource":"arn:aws:elasticfilesystem:<region>:<acct>:file-system/<fs-id>"},
 {"Sid":"MountViaAnyAPOnly","Effect":"Allow","Action":["elasticfilesystem:ClientMount","elasticfilesystem:ClientWrite"],
  "Resource":"arn:aws:elasticfilesystem:<region>:<acct>:file-system/<fs-id>",
  "Condition":{"StringLike":{"elasticfilesystem:AccessPointArn":"arn:aws:elasticfilesystem:<region>:<acct>:access-point/*"}}},
 {"Sid":"Ecr","Effect":"Allow","Action":["ecr:GetAuthorizationToken","ecr:BatchGetImage","ecr:GetDownloadUrlForLayer","ecr:BatchCheckLayerAvailability"],"Resource":"*"},
 {"Sid":"Logs","Effect":"Allow","Action":["logs:CreateLogGroup","logs:CreateLogStream","logs:PutLogEvents","logs:DescribeLogStreams","logs:DescribeLogGroups"],"Resource":"*"}]}
```

实测发现：`DescribeAccessPoints(FileSystemId=...)` 这种按文件系统列出全部 access point 的调用会被这条带 tag 条件的策略拒绝（AccessDenied）。所以查找改成两步：先用 `tag:GetResources` 按 tag 找到 ARN，再调用 `DescribeAccessPoints(AccessPointId=...)` 校验，这一步受 tag 条件约束。

### 7.4 实测结果（us-east-2，2026-12-29）

| 测试 | 结果 |
|---|---|
| 3 个 session（A/B/C）冷启动：查 tag → 挂载 → 写 10×1 MiB | ✅ 成功，uid=0；每个 session 只看到自己的 10 个文件 |
| 同一 session 再调用 | ✅ 0.4 s，复用已有挂载 |
| **停止 session A，用同一 sid 再调用** | ✅ 新 microVM 重新查找、重新挂载（mount 0.53 s），**A 的 10 个文件都在** |
| B 列出整个文件系统的 access point | ❌ AccessDenied |
| B 用 `DescribeAccessPoints` 查询 A 的 access point | ❌ AccessDenied（session 级 tag 条件生效） |
| **B 直接用 A 的 fsap-id 执行 mount** | ⚠️ **挂载成功，读到了 A 的文件**（IAM 拦不住） |
| 没有对应 access point 的 session | 查不到，返回错误，不挂载 |

挂载耗时（5 个新 session，由 agent 内部计时）：

| 指标 | 中位数 | 范围 |
|---|---|---|
| 按 tag 查找 access point | 0.19 s | 0.18～0.22 |
| `mount -t efs`（TLS+IAM） | 0.87 s | 0.51～1.16 |
| **从查找到可写入** | **1.08 s** | 0.72～1.36 |
| 整次冷调用（客户端视角） | 2.9 s | 2.5～3.1 |

Runtime 刚 READY 后的前两个 session，mount 用了 5.1～5.5 s，之后都在 1 s 左右。

### 7.5 弊端与为什么 IAM 拦不住
- 按 [Service Authorization Reference – Amazon EFS][efs-authz]，`ClientMount/ClientWrite/ClientRootAccess` 的资源类型只有 **file-system**，可用条件键是文件系统的 `aws:ResourceTag/*`、`elasticfilesystem:AccessPointArn`、`AccessedViaMountTarget`、`AccessedViaRegionalEndpoint`。**没有 access point 的 tag 条件**。
- access point 的 ARN 是随机的 `fsap-xxx`，和 sid 没有对应关系，也就没法写出 `AccessPointArn = f(${aws:AgentCoreRuntimeSourceSid})` 这样的条件。
- 所以隔离只能依赖两点：fsap-id 不可猜，以及 agent 代码只按自己的 sid 去查找。一旦 agent 被提示注入或代码有漏洞，就可能越权挂载别人的 access point。
- 其他弊端：需要容器镜像（≤2 GB）和 root；VPC 模式；access point 的生命周期要后端自己管（创建、删除、处理孤儿）；每个文件系统最多 10,000 个 access point；容器里起不了 `amazon-efs-mount-watchdog`（无 systemd），TLS 隧道没有自动重连（推测：长 session 有断线风险）。

### 7.6 规模测试：2,500 个 session × 2,500 个 access point

#### 配额（us-east-2）

| 配额 | 值 | 是否可调 | 来源 |
|---|---|---|---|
| **AgentCore Active session workloads per account** | **2,500**（us-east-1 / us-west-2 为 5,000） | ✅ Service Quotas | [AgentCore quotas][ac-quotas]。这是 Runtime 账号级配额，V1/V2 共用，**不是 V2 特有的限制** |
| AgentCore 新 session 创建速率 | 25 TPS | ✅ | [AgentCore quotas][ac-quotas] |
| AgentCore 数据面 API | 1,000 TPS | ✅ | [AgentCore quotas][ac-quotas] |
| **EFS Access points per file system** | **10,000** | ❌ | Service Quotas / [EFS quotas][efs-quotas] |
| EFS 每个文件系统的连接数 | 25,000 | — | [EFS quotas][efs-quotas] |

同一时刻在线的 session 数受 AgentCore 2,500 的配额限制。本测试让 2,500 个 session **同时在线**：每个 session 挂自己的 access point 并写 1 MiB，之后不停止。

#### 第一版（agent 冷启动时调 EFS API 按 tag 查找 access point）：被 EFS 控制面 API 限流卡住

| 轮次 | 新 session 速率 | 成功 / 2,500 | 失败原因 |
|---|---|---|---|
| 1 | 20/s，SDK 默认重试 | **124** | 2,376 个全部是 `DescribeAccessPoints` ThrottlingException |
| 2 | 10/s，adaptive 重试 15 次 | **1,713** | 787 个是 `DescribeAccessPoints` 重试 15 次后仍限流；成功的 lookup p50 **21.7 s**、p99 128 s（mount p50 仍是 0.7 s） |

单独压测（50 并发，20 s）：`DescribeAccessPoints(AccessPointId)` 成功约 **5.5 次/s**，`tag:GetResources` 约 31 次/s。EFS 控制面 API 有账号级 TPS 限制，"每个 session 冷启动都调一次 EFS API"这种设计在规模上走不通。超出 AgentCore 配额的新 session 会直接返回 `ServiceQuotaExceededException: maxVms limit exceeded for account`。

#### 解决办法：DynamoDB 映射表 + session 级 IAM 键（第二版，推荐）

思路是把查找从 EFS 控制面挪出去。agent 在数据路径上只调用 DynamoDB `GetItem`（按需模式）和 NFS mount，不再调用 EFS API。

1. **后端**在创建 access point 时（这一步本来就受 EFS `CreateAccessPoint` 限制，实测约 1 个/s，应**预先或异步创建**），同时写一条映射：`sid → {ap, fs}`，表名 `agentcore-session-ap-map`，分区键为 `sid`。
2. **agent** 首次调用时 `GetItem(sid=<自己的 runtimeSessionId>)` 拿到 fsap-id，然后 `mount -t efs -o tls,iam,accesspoint=<fsap>`。
3. **IAM**：执行角色只允许读分区键等于**自己 session ID** 的那一项（`dynamodb:LeadingKeys` + `${aws:AgentCoreRuntimeSourceSid}`）。所以 session A 查不到 B 的 fsap-id。

```json
{"Sid":"ReadOnlyOwnSessionMapping","Effect":"Allow","Action":"dynamodb:GetItem",
 "Resource":"arn:aws:dynamodb:<region>:<acct>:table/agentcore-session-ap-map",
 "Condition":{"ForAllValues:StringEquals":{"dynamodb:LeadingKeys":["${aws:AgentCoreRuntimeSourceSid}"]}}}
```

这样执行角色**不再需要** `elasticfilesystem:DescribeAccessPoints` 和 `tag:GetResources`。agent 代码见 [`per-session/agent.py`](./per-session/agent.py)（环境变量 `LOOKUP=ddb`、`MAP_TABLE=...`），建表、写映射、加策略的脚本见 [`per-session/ddb_setup.py`](./per-session/ddb_setup.py)，规模测试见 [`per-session/scale_test.py`](./per-session/scale_test.py)。

```bash
# 后端：建 AP 的同时写映射（示例）
aws dynamodb create-table --table-name agentcore-session-ap-map \
  --attribute-definitions AttributeName=sid,AttributeType=S --key-schema AttributeName=sid,KeyType=HASH \
  --billing-mode PAY_PER_REQUEST
AP=$(aws efs create-access-point --file-system-id $FS_ID --posix-user Uid=1000,Gid=1000 \
  --root-directory "Path=/sessions/$SID,CreationInfo={OwnerUid=1000,OwnerGid=1000,Permissions=750}" \
  --tags Key=sessionid,Value=$SID --query AccessPointId --output text)
aws dynamodb put-item --table-name agentcore-session-ap-map \
  --item "{\"sid\":{\"S\":\"$SID\"},\"ap\":{\"S\":\"$AP\"},\"fs\":{\"S\":\"$FS_ID\"}}"
# Runtime 环境变量加 LOOKUP=ddb, MAP_TABLE=agentcore-session-ap-map
```

**第二版实测结果（2026-12-29，新 session 速率 20/s，并发 100）**

| 阶段 | 结果 |
|---|---|
| 2,500 个 session 首次调用（GetItem → mount → 写 1 MiB） | ✅ **2,500 / 2,500 成功，0 失败，0 限流**，耗时 132 s（约 19 个 session/s，接近设定的 20/s） |
| 2,500 个同时在线，各再调用一次 | ✅ 2,500 个挂载都还在；warm p50 0.39 s，最大 0.68 s |
| 在线已满时再开 30 个新 session | ❌ 全部 `ServiceQuotaExceededException: maxVms limit exceeded`，说明 2,500 的配额确实生效 |
| session A 读 B 的映射项 | ❌ `AccessDeniedException`（`dynamodb:LeadingKeys` 生效） |
| 2,500 个全部 stop，再用原 sid 全部恢复 | ✅ **2,500 / 2,500 数据都在**（重新 GetItem、重新 mount、看到原文件），调用 p50 2.4 s |

耗时（agent 内部计时，2,500 个样本）：

| 环节 | p50 | p90 | p99 | max |
|---|---|---|---|---|
| DynamoDB GetItem 查映射 | **0.051 s** | 0.058 s | 0.103 s | 0.27 s |
| `mount -t efs`（TLS+IAM） | **0.645 s** | 1.035 s | 5.38 s | 5.82 s |
| **查找 → 可写入** | **0.712 s** | 1.104 s | 5.55 s | 6.04 s |
| 整次冷调用（客户端视角） | 2.50 s | 2.90 s | 9.31 s | 9.90 s |

对比第一版：查找从 p50 21.7 s 降到 0.05 s，成功率从 5%～68% 升到 100%。

#### 仍然存在的弊端
- **挂载层的 IAM 缺口没变**：`ClientMount` 仍然不能按 access point 的 tag 或 ID 限制到某个 session。agent 一旦通过其他途径拿到别人的 fsap-id（例如被提示注入），仍然可以挂载。DynamoDB 这一层只是把"正常途径能拿到的 fsap-id"限制成了自己的那个。
- access point 的创建受 EFS API 限制（约 1 个/s），1 万个要约 2.8 小时。必须预先或异步创建，不能放在 session 启动的关键路径上。
- 每个文件系统最多 10,000 个 access point，超过就要拆成多个文件系统，映射表里记录 `fs`。
- 需要容器镜像 + root + VPC。容器里没有 systemd，`amazon-efs-mount-watchdog` 起不来。

---

## 文件

| 文件 | 说明 |
|---|---|
| [`agent_main.py`](./agent_main.py) | Agent 代码（打包为 main.py） |
| [`run.py`](./run.py) | 步骤 1～5 一键脚本（`VPC_ID`、`SUBNET_IDS`、`CODE_BUCKET` 环境变量），状态保存在 state.json，可以按步骤重跑：`python3 run.py step4` |
| [`neg2.py`](./neg2.py) | 反向测试用例 B（宽泛权限角色挂 AP1） |
| [`probe.py`](./probe.py) | 挂载耗时对照测试 |
| [`per-session/`](./per-session/) | 第七节：每个 session 一个 access point（Dockerfile、agent.py、run.py、ddb_setup.py、scale_test.py） |

## 引用的 AgentCore 文档

- [File system configurations for AgentCore Runtime][fs]：总览、[EFS 挂载流程][fs-efs-flow]、[IAM 权限][fs-iam]、[配置 EFS access point][fs-cfg-efs]、[限制][fs-limits]、[生命周期][fs-lifecycle]、[调用][fs-invoke]、[AZ 选择][fs-az]、[排障][fs-trouble]
- [Mount your own file systems in your container][fuse-nfs]、[Session context keys][sessions-keys]
- [Configure Amazon Bedrock AgentCore Runtime in a VPC – Connecting to Amazon EFS or Amazon S3 Files][vpc-sg]、[Supported Availability Zones][vpc-az]
- AWS CLI：`aws bedrock-agentcore-control create-agent-runtime help`（`--filesystem-configurations`）、`aws bedrock-agentcore stop-runtime-session help`
- EFS：[Working with access points](https://docs.aws.amazon.com/efs/latest/ug/efs-access-points.html)、[Using IAM to control file system data access](https://docs.aws.amazon.com/efs/latest/ug/iam-access-control-nfs-efs.html)

[fs-s3-per-session]: https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-filesystem-configurations.html#configure-s3-bucket-mount-per-session
[fuse-nfs]: https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-fuse-mounts.html#runtime-fuse-mounts-nfs
[sessions]: https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-sessions.html
[sessions-keys]: https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-sessions.html#runtime-session-isolation
[efs-authz]: https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonelasticfilesystem.html
[ac-quotas]: https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/bedrock-agentcore-limits.html
[efs-quotas]: https://docs.aws.amazon.com/efs/latest/ug/limits.html
[fs]: https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-filesystem-configurations.html
[fs-byo]: https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-filesystem-configurations.html#_bring_your_own_file_systems
[fs-efs-flow]: https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-filesystem-configurations.html#_amazon_efs_mount_flow
[fs-iam]: https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-filesystem-configurations.html#byo-file-system-iam-permissions
[fs-cfg-efs]: https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-filesystem-configurations.html#_configure_an_amazon_efs_access_point
[fs-limits]: https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-filesystem-configurations.html#_limits
[fs-lifecycle]: https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-filesystem-configurations.html#_lifecycle_behavior
[fs-invoke]: https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-filesystem-configurations.html#invoke-with-session-storage
[fs-how]: https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-filesystem-configurations.html#_how_agentcore_mounts_file_systems
[fs-az]: https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-filesystem-configurations.html#_subnet_and_availability_zone_selection
[fs-trouble]: https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-filesystem-configurations.html#_troubleshoot_bring_your_own_file_system_mounts
[vpc-sg]: https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/agentcore-vpc.html#agentcore-security-groups-filesystem
[vpc-az]: https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/agentcore-vpc.html#agentcore-supported-azs
