# zuxia-spider
用于爬取足下成长系统，实验平台已上传的图片   

## 依赖
```
pip install requests
```
## 使用
[下载源码](https://github.com/wazhrrr/zuxia-spider/archive/refs/tags/v1.0.0.zip)  
修改 login.py 中账号密码  
运行 course_images.py 按提示选择要爬取的内容即可

## 目录结构
```
 main/
 ├── course_images.py       主入口
 ├── experiment_images.py   单图下载（Cookie/参数/魔数校验）
 ├── platform_api.py        取数层（接口映射/编号解析/交互选择）
 ├── login.py               OAuth2 登录
 ├── config/endpoints.json  接口的配置
```
