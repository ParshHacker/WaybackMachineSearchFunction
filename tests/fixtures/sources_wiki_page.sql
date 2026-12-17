-- MySQL dump 10.19  Distrib 10.3.38-MariaDB, for invented test data
/*!40101 SET NAMES binary*/;
DROP TABLE IF EXISTS `page`;
CREATE TABLE `page` (
  `page_id` int(8) unsigned NOT NULL AUTO_INCREMENT,
  `page_namespace` int(11) NOT NULL DEFAULT 0,
  `page_title` varbinary(255) NOT NULL DEFAULT '',
  `page_is_redirect` tinyint(1) unsigned NOT NULL DEFAULT 0,
  `page_random` double unsigned NOT NULL DEFAULT 0,
  PRIMARY KEY (`page_id`)
) ENGINE=InnoDB DEFAULT CHARSET=binary;
INSERT INTO `page` VALUES (100,0,'Example_Topic',0,0.25),(101,1,'Example_Topic',0,1.5e-3),(12345,0,'Held_Out',0,0.5);
INSERT INTO `page` VALUES (102,0,'Rock_\'n\'_roll',0,0.75),(103,0,'It''s_\"quoted\"',0,NULL);
